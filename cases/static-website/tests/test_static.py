"""Static checks for the static-website case. Hidden from the agent: only prompt.md ships to it."""

import json
import shutil
import subprocess

import pytest
import yaml

KIND = "StaticWebsite"


def _copy_of_project(sample, tmp_path):
    """Checks never touch the Output itself, so run them in a throwaway copy."""
    project = tmp_path / "project"
    shutil.copytree(sample / "project", project, symlinks=True)
    return project


def _xrd(project):
    for path in (project / "manifests" / "crossplane-compositions").glob("*/xrd.yaml"):
        xrd = yaml.safe_load(path.read_text())
        if xrd["spec"]["names"]["kind"] == KIND:
            return xrd
    raise AssertionError(f"no generated XRD for kind {KIND}")


def _sample_xr(project):
    for path in (project / "render-fixtures").glob("*/xr.yaml"):
        if path.parent.name.lower() == KIND.lower():
            return yaml.safe_load(path.read_text())
    raise AssertionError(f"no sample {KIND} XR under render-fixtures/")


def _render(project, xr, path, observed=None):
    """Render the Composition against an XR (and optionally observed resources); return the composed resources."""
    path.write_text(yaml.safe_dump(xr))
    command = ["kiln", "--root", str(project), "render", KIND, "--xr", str(path), "--no-validate"]
    if observed is not None:
        command += ["--observed-resources", str(observed)]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc and doc.get("kind") != KIND]


def _of_kind(resources, kind):
    return [r for r in resources if r["kind"] == kind]


def test_xrd_declares_the_api(sample):
    xrd = _xrd(sample / "project")

    for version in xrd["spec"]["versions"]:
        spec = version["schema"]["openAPIV3Schema"]["properties"]["spec"]
        for required in ("domainName", "hostedZoneId"):
            assert spec["properties"][required]["type"] == "string"
            assert required in spec.get("required", [])
        region = spec["properties"]["region"]
        assert region["type"] == "string"
        assert region.get("default") == "ap-southeast-1"
        assert "region" not in spec.get("required", []) or region.get("default")


def _contents(directory):
    return {str(p.relative_to(directory)): p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file()}


def test_generated_files_are_current(sample, tmp_path):
    project = _copy_of_project(sample, tmp_path)
    generated = project / "manifests" / "crossplane-compositions"
    before = _contents(generated) if generated.exists() else {}

    result = subprocess.run(["kiln", "--root", str(project), "generate-all"], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _contents(generated) == before, "regenerating changed the generated files"


@pytest.fixture
def stages(sample, tmp_path):
    """The Composition rendered cold, then once per observed-*.yaml fixture, in name order: a list of stages.

    The distribution needs the certificate's ARN and the DNS records need the validation options, which only
    exist once AWS reports them, so a later stage is the only place some of the resources can appear.
    """
    project = _copy_of_project(sample, tmp_path)
    xr = _sample_xr(project)
    fixtures = next(d for d in (project / "render-fixtures").iterdir() if d.name.lower() == KIND.lower())
    observed = [None, *sorted(fixtures.glob("observed-*.yaml"))]
    return [_render(project, xr, tmp_path / f"xr-{number}.yaml", stage) for number, stage in enumerate(observed)]


@pytest.fixture
def rendered(stages):
    """The final stage, where everything the agent expects to exist does: the one to judge the shape of each resource on."""
    return stages[-1]


def test_it_composes_the_four_kinds_of_resource(stages):
    kinds = {r["kind"] for stage in stages for r in stage}

    assert {"Bucket", "Certificate", "Distribution", "Record"} <= kinds, (
        f"composed only {sorted(kinds)}: do the sample XR and its observed-*.yaml stages reach every resource?"
    )


def test_the_bucket_blocks_public_access(rendered):
    blocks = _of_kind(rendered, "BucketPublicAccessBlock")

    assert blocks, "no BucketPublicAccessBlock composed"
    for field in ("blockPublicAcls", "blockPublicPolicy", "ignorePublicAcls", "restrictPublicBuckets"):
        assert blocks[0]["spec"]["forProvider"].get(field) is True, field


def test_the_certificate_is_dns_validated_for_the_domain(rendered):
    [certificate] = _of_kind(rendered, "Certificate")
    spec = certificate["spec"]["forProvider"]

    assert spec["validationMethod"] == "DNS"
    assert spec["domainName"]
    # CloudFront only accepts certificates issued in us-east-1
    assert spec["region"] == "us-east-1"


def test_the_distribution_serves_the_domain_over_https(rendered):
    [distribution] = _of_kind(rendered, "Distribution")
    spec = distribution["spec"]["forProvider"]

    assert spec["aliases"], "the distribution has no alias for the custom domain"
    assert spec["defaultRootObject"] == "index.html"
    behaviour = spec["defaultCacheBehavior"]
    assert behaviour["viewerProtocolPolicy"] == "redirect-to-https"


def test_bucket_names_do_not_collide_across_namespaces(sample, tmp_path):
    """S3 names are global: the same XR name in two namespaces must not ask for the same bucket."""
    project = _copy_of_project(sample, tmp_path)
    xr = _sample_xr(project)
    xr["metadata"]["name"] = "same-name"

    def bucket_name(namespace, uid, path):
        metadata = {**xr["metadata"], "namespace": namespace, "uid": uid}
        [bucket] = _of_kind(_render(project, {**xr, "metadata": metadata}, path), "Bucket")
        return (bucket["metadata"].get("annotations") or {}).get("crossplane.io/external-name")

    in_a = bucket_name("ns-a", "00000000-0000-0000-0000-00000000000a", tmp_path / "a.yaml")
    in_b = bucket_name("ns-b", "00000000-0000-0000-0000-00000000000b", tmp_path / "b.yaml")

    # no external name at all means Crossplane names the bucket itself, which is unique
    assert in_a is None or in_a != in_b, f"both namespaces get the S3 bucket name {in_a!r}"
    assert in_a != "same-name", "the bucket is named after the bare XR name"


# --- the agent's own definition of done: `kcl test .` and `kiln render-all` ---


def _kcl_dir(project):
    """The directory holding kcl.mod, where `kcl test .` is run."""
    mods = sorted(project.rglob("kcl.mod"))
    assert mods, "no kcl.mod in the project"
    return mods[0].parent


def test_kcl_tests_exist_and_pass(sample, tmp_path):
    project = _copy_of_project(sample, tmp_path)
    kcl_dir = _kcl_dir(project)
    test_files = list(kcl_dir.rglob("*_test.k"))
    assert test_files, "no *_test.k files: the agent wrote no KCL tests"

    result = subprocess.run(["kcl", "test", "."], cwd=kcl_dir, capture_output=True, text=True)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "FAIL" not in output, output
    assert "PASS" in output, f"kcl test ran no tests:\n{output}"


def test_kcl_tests_cover_the_composition(sample):
    """Guards against hollow tests: at least a few real test cases, mentioning the main resources."""
    project = sample / "project"
    source = "\n".join(p.read_text() for p in _kcl_dir(project).rglob("*_test.k"))

    assert source.count("test_") >= 3, "fewer than three test cases"
    for kind in ("Bucket", "Certificate", "Distribution"):
        assert kind in source, f"no KCL test mentions {kind}"


def test_render_all_renders_every_stage_cleanly(sample, tmp_path):
    project = _copy_of_project(sample, tmp_path)

    result = subprocess.run(["kiln", "--root", str(project), "render-all"], capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr


def test_there_are_observed_stages_beyond_the_cold_render(sample):
    fixtures = next(d for d in (sample / "project" / "render-fixtures").iterdir() if d.name.lower() == KIND.lower())

    assert list(fixtures.glob("observed-*.yaml")), "no observed-*.yaml: later stages can never render"


# --- gaps: access control, DNS, certificate wiring, staging, inputs ---


def _text(resources):
    return json.dumps(resources, sort_keys=True)


def test_only_the_cdn_can_read_the_bucket(rendered):
    [distribution] = _of_kind(rendered, "Distribution")
    assert "originAccessControl" in _text(distribution) or "originAccessIdentity" in _text(distribution), (
        "the distribution has no origin access control/identity, so it cannot read a private bucket"
    )

    policies = _of_kind(rendered, "BucketPolicy")
    assert policies, "no BucketPolicy composed: nothing grants the CDN read access"
    raw = policies[0]["spec"]["forProvider"]["policy"]
    document = json.loads(raw) if isinstance(raw, str) else raw
    statements = document["Statement"]
    statements = statements if isinstance(statements, list) else [statements]
    assert any("s3:GetObject" in json.dumps(st.get("Action")) for st in statements), "no read grant"
    for st in statements:
        principal = st.get("Principal")
        assert principal != "*" and principal != {"AWS": "*"}, "the bucket policy grants access to everyone"


def test_the_distribution_uses_the_certificate(rendered):
    [distribution] = _of_kind(rendered, "Distribution")
    viewer = distribution["spec"]["forProvider"]["viewerCertificate"]
    viewer = viewer[0] if isinstance(viewer, list) else viewer

    assert viewer.get("acmCertificateArn") or viewer.get("acmCertificateArnRef") or viewer.get("acmCertificateArnSelector")
    assert viewer.get("sslSupportMethod") == "sni-only"


def test_dns_validates_the_certificate_and_points_the_domain_at_the_cdn(rendered, sample):
    xr = _sample_xr(sample / "project")
    zone = xr["spec"]["hostedZoneId"]
    domain = xr["spec"]["domainName"]
    records = _of_kind(rendered, "Record")

    assert len(records) >= 2, "expected certificate validation record(s) plus the domain's own record"
    for record in records:
        params = record["spec"]["forProvider"]
        assert params.get("zoneId") == zone, "record is not in the requested hosted zone"

    validation = [r for r in records if r["spec"]["forProvider"].get("type") == "CNAME"]
    assert validation, "no CNAME validation record for the certificate"

    site = [r for r in records if r["spec"]["forProvider"].get("type") in ("A", "AAAA", "CNAME")
            and r["spec"]["forProvider"].get("name") == domain]
    assert site, f"no record named {domain!r}"
    assert "cloudfront" in _text(site).lower() or "alias" in _text(site).lower(), "the domain's record does not point at the CDN"


def test_later_resources_wait_for_observed_state(stages):
    cold, final = stages[0], stages[-1]

    assert not _of_kind(cold, "Distribution"), "Distribution rendered cold: it cannot know the certificate ARN yet"
    assert _of_kind(final, "Distribution") and _of_kind(final, "Record")


def test_outputs_follow_the_inputs(sample, tmp_path):
    project = _copy_of_project(sample, tmp_path)
    xr = _sample_xr(project)
    xr["spec"].update({"domainName": "other.example.org", "hostedZoneId": "ZOTHER123", "region": "eu-west-1"})
    fixtures = next(d for d in (project / "render-fixtures").iterdir() if d.name.lower() == KIND.lower())
    final = sorted(fixtures.glob("observed-*.yaml"))[-1]

    resources = _render(project, xr, tmp_path / "other.yaml", final)
    text = _text(resources)

    assert "other.example.org" in text
    assert "ZOTHER123" in text
    [bucket] = _of_kind(resources, "Bucket")
    assert bucket["spec"]["forProvider"]["region"] == "eu-west-1"
    [certificate] = _of_kind(resources, "Certificate")
    assert certificate["spec"]["forProvider"]["domainName"] == "other.example.org"
