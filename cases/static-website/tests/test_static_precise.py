"""Precise static checks for the static-website case. Hidden from the agent: only prompt.md ships to it.

test_static.py asks broad questions ("is the distribution wired to the certificate?") and, when the answer is no,
pytest prints the rendered resources. These ask one narrow question per test, about one field of one resource, and
every failure says which resource, which field, what was expected and what was found. Nothing here replaces
test_static.py: a sample that fails both is failing for the reason named here.
"""

import json
import shutil
import subprocess
import uuid

import pytest
import yaml

KIND = "StaticWebsite"
MISSING = object()


# --- helpers: build the stages, and describe what was found when something is missing --------------------------


def _project(sample, tmp_path):
    project = tmp_path / "project"
    shutil.copytree(sample / "project", project, symlinks=True)
    return project


def _fixtures_dir(project):
    root = project / "render-fixtures"
    for directory in root.iterdir() if root.is_dir() else []:
        if directory.name.lower() == KIND.lower():
            return directory
    raise AssertionError(f"no render-fixtures/{KIND.lower()}/ directory: the agent wrote no sample {KIND} to render")


def _sample_xr(project):
    path = _fixtures_dir(project) / "xr.yaml"
    assert path.exists(), f"{path.relative_to(project)} does not exist: no sample {KIND} to render"
    return yaml.safe_load(path.read_text())


def _render(project, xr, path, observed=None):
    path.write_text(yaml.safe_dump(xr))
    command = ["kiln", "--root", str(project), "render", KIND, "--xr", str(path), "--no-validate"]
    if observed is not None:
        command += ["--observed-resources", str(observed)]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, f"kiln render failed ({observed.name if observed else 'cold'}):\n{result.stdout}{result.stderr}"
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc and doc.get("kind") != KIND]


def _stage_names(project):
    return ["cold", *[p.name for p in sorted(_fixtures_dir(project).glob("observed-*.yaml"))]]


def _kinds(resources):
    counts = {}
    for resource in resources:
        counts[resource["kind"]] = counts.get(resource["kind"], 0) + 1
    return counts


@pytest.fixture
def project(sample, tmp_path):
    return _project(sample, tmp_path)


@pytest.fixture
def xr(project):
    return _sample_xr(project)


@pytest.fixture
def stages(project, xr, tmp_path):
    """name -> resources composed at that stage: 'cold', then each observed-*.yaml in name order."""
    observed = [None, *sorted(_fixtures_dir(project).glob("observed-*.yaml"))]
    names = _stage_names(project)
    return {
        name: _render(project, xr, tmp_path / f"xr-{number}.yaml", stage)
        for number, (name, stage) in enumerate(zip(names, observed))
    }


@pytest.fixture
def final(stages):
    """The last stage, where everything the agent expects to exist does. Its name is in every message below."""
    name = list(stages)[-1]
    return Final(name, stages[name])


class Final(list):
    def __init__(self, name, resources):
        super().__init__(resources)
        self.stage = name


def one(final, kind):
    """The single resource of this kind in the final stage, or a message saying what is there instead."""
    found = [r for r in final if r["kind"] == kind]
    assert found, f"no {kind} composed in stage {final.stage!r}; it composed {_kinds(final)}"
    assert len(found) == 1, (
        f"{len(found)} {kind}s composed in stage {final.stage!r}, expected 1: "
        f"{[r['metadata'].get('annotations', {}).get('crossplane.io/composition-resource-name') for r in found]}"
    )
    return found[0]


def all_of(final, kind):
    found = [r for r in final if r["kind"] == kind]
    assert found, f"no {kind} composed in stage {final.stage!r}; it composed {_kinds(final)}"
    return found


def field(resource, path):
    """resource.spec.forProvider.<path>, where path is dotted and a number indexes a list.

    A missing field reports where the walk stopped and which keys were there, instead of a bare KeyError.
    """
    node, walked = resource["spec"]["forProvider"], "spec.forProvider"
    for part in path.split("."):
        if isinstance(node, list) and part.isdigit():
            assert int(part) < len(node), f"{resource['kind']}.{walked} has {len(node)} item(s), no item {part}"
            node, walked = node[int(part)], f"{walked}.{part}"
        elif isinstance(node, dict) and part in node:
            node, walked = node[part], f"{walked}.{part}"
        else:
            have = sorted(node) if isinstance(node, dict) else f"a {type(node).__name__}"
            raise AssertionError(f"{resource['kind']}.{walked} has no {part!r}; it has {have}")
    return node


def expect(resource, path, expected):
    actual = field(resource, path)
    assert actual == expected, f"{resource['kind']}.spec.forProvider.{path}: expected {expected!r}, got {actual!r}"


def policy_statements(policy_resource):
    raw = field(policy_resource, "policy")
    document = json.loads(raw) if isinstance(raw, str) else raw
    statements = document["Statement"]
    return statements if isinstance(statements, list) else [statements]


# --- the shape of what is composed ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    ["Bucket", "BucketPublicAccessBlock", "BucketPolicy", "Certificate", "Distribution"],
)
def test_the_final_stage_composes_exactly_one(final, kind):
    one(final, kind)


def test_the_distribution_is_not_composed_cold(stages):
    cold = list(stages)[0]
    assert _kinds(stages[cold]).get("Distribution", 0) == 0, (
        f"a Distribution is composed in the {cold!r} stage, before the certificate ARN can be known; "
        f"it composed {_kinds(stages[cold])}"
    )


# --- the bucket ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["blockPublicAcls", "blockPublicPolicy", "ignorePublicAcls", "restrictPublicBuckets"])
def test_the_public_access_block_sets(final, flag):
    expect(one(final, "BucketPublicAccessBlock"), flag, True)


def test_the_bucket_is_in_the_requested_region(final, xr):
    expect(one(final, "Bucket"), "region", xr["spec"].get("region", "ap-southeast-1"))


# --- the certificate -----------------------------------------------------------------------------------------


def test_the_certificate_is_for_the_domain(final, xr):
    expect(one(final, "Certificate"), "domainName", xr["spec"]["domainName"])


def test_the_certificate_validates_by_dns(final):
    expect(one(final, "Certificate"), "validationMethod", "DNS")


def test_the_certificate_is_in_us_east_1_whatever_the_bucket_region(final, xr):
    certificate = one(final, "Certificate")
    expect(certificate, "region", "us-east-1")
    assert xr["spec"].get("region", "ap-southeast-1") != "us-east-1", "the sample XR must use a region other than us-east-1"


# --- the distribution ----------------------------------------------------------------------------------------


def test_the_distribution_serves_the_domain(final, xr):
    aliases = field(one(final, "Distribution"), "aliases")
    assert xr["spec"]["domainName"] in aliases, f"Distribution aliases are {aliases!r}, expected them to include {xr['spec']['domainName']!r}"


def test_the_distribution_serves_index_html_at_the_root(final):
    expect(one(final, "Distribution"), "defaultRootObject", "index.html")


def test_the_distribution_redirects_http_to_https(final):
    expect(one(final, "Distribution"), "defaultCacheBehavior.viewerProtocolPolicy", "redirect-to-https")


def test_the_distribution_uses_sni_for_the_certificate(final):
    expect(one(final, "Distribution"), "viewerCertificate.sslSupportMethod", "sni-only")


def test_the_distribution_names_the_certificate_arn(final):
    viewer = field(one(final, "Distribution"), "viewerCertificate")
    if isinstance(viewer, list):
        viewer = viewer[0]
    keys = ("acmCertificateArn", "acmCertificateArnRef", "acmCertificateArnSelector")
    assert any(viewer.get(key) for key in keys), f"Distribution viewerCertificate sets none of {keys}; it has {sorted(viewer)}"


def test_the_distribution_reads_the_bucket_through_an_origin_access_control(final):
    origin = field(one(final, "Distribution"), "origin.0")
    keys = ("originAccessControlId", "originAccessControlIdRef", "originAccessControlIdSelector")
    assert any(origin.get(key) for key in keys), (
        f"Distribution origin sets none of {keys}, so the CDN cannot sign requests to the private bucket; "
        f"it has {sorted(origin)}"
    )


# --- the bucket policy ---------------------------------------------------------------------------------------


def test_the_bucket_policy_grants_get_object(final):
    statements = policy_statements(one(final, "BucketPolicy"))
    actions = [st.get("Action") for st in statements]
    assert any("s3:GetObject" in json.dumps(action) for action in actions), f"no statement allows s3:GetObject; the actions are {actions!r}"


def test_the_bucket_policy_grants_it_to_cloudfront_only(final):
    statements = policy_statements(one(final, "BucketPolicy"))
    principals = [st.get("Principal") for st in statements if st.get("Effect") == "Allow"]
    assert principals, f"the bucket policy has no Allow statement: {[st.get('Effect') for st in statements]!r}"
    for principal in principals:
        assert principal not in ("*", {"AWS": "*"}), f"an Allow statement is for everyone: Principal={principal!r}"
        assert "cloudfront.amazonaws.com" in json.dumps(principal), f"an Allow statement is for {principal!r}, not cloudfront.amazonaws.com"


def test_the_bucket_policy_is_on_the_bucket_it_covers(final):
    policy = one(final, "BucketPolicy")
    bucket = field(policy, "bucket")
    resources = [st.get("Resource") for st in policy_statements(policy)]
    assert bucket, "BucketPolicy.spec.forProvider.bucket is empty"
    assert any(bucket in json.dumps(r) for r in resources), f"no statement's Resource mentions the bucket {bucket!r}; they are {resources!r}"


# --- DNS -----------------------------------------------------------------------------------------------------


def test_every_record_is_in_the_requested_hosted_zone(final, xr):
    for record in all_of(final, "Record"):
        name = field(record, "name")
        zone = field(record, "zoneId")
        assert zone == xr["spec"]["hostedZoneId"], f"Record {name!r} is in zone {zone!r}, expected {xr['spec']['hostedZoneId']!r}"


def test_there_is_a_dns_validation_record(final):
    records = all_of(final, "Record")
    cnames = [r for r in records if field(r, "type") == "CNAME"]
    assert cnames, f"no CNAME record to validate the certificate; the records are {[(field(r, 'type'), field(r, 'name')) for r in records]!r}"


def test_there_is_a_record_for_the_domain(final, xr):
    domain = xr["spec"]["domainName"]
    records = all_of(final, "Record")
    named = [r for r in records if field(r, "name").rstrip(".") == domain and field(r, "type") in ("A", "AAAA")]
    assert named, f"no A/AAAA record named {domain!r}; the records are {[(field(r, 'type'), field(r, 'name')) for r in records]!r}"


def test_the_record_for_the_domain_points_at_the_cdn(final, xr):
    domain = xr["spec"]["domainName"]
    [record] = [r for r in all_of(final, "Record") if field(r, "name").rstrip(".") == domain and field(r, "type") in ("A", "AAAA")]
    target = field(record, "alias.name")
    assert "cloudfront.net" in target, f"the record for {domain!r} points at {target!r}, not a cloudfront.net name"


# --- inputs flow through -------------------------------------------------------------------------------------


def test_changing_the_inputs_changes_the_outputs(project, xr, tmp_path):
    changed = json.loads(json.dumps(xr))
    changed["spec"].update({"domainName": "other.example.org", "hostedZoneId": "ZOTHER123", "region": "eu-west-1"})
    last = sorted(_fixtures_dir(project).glob("observed-*.yaml"))[-1]
    final = Final(last.name, _render(project, changed, tmp_path / "other.yaml", last))

    expect(one(final, "Bucket"), "region", "eu-west-1")
    expect(one(final, "Certificate"), "domainName", "other.example.org")
    assert "other.example.org" in field(one(final, "Distribution"), "aliases")
    stale = [(field(r, "name"), field(r, "zoneId")) for r in all_of(final, "Record") if field(r, "zoneId") != "ZOTHER123"]
    assert not stale, f"records still in the sample's hosted zone, not ZOTHER123: {stale!r}"


# --- bucket names are globally unique ------------------------------------------------------------------------


def test_two_xrs_with_the_same_name_get_different_bucket_names(project, xr, tmp_path):
    """Same metadata.name, different namespace, uid (realistic, random) and domain: S3 would reject the second bucket.

    The domains differ because a name built from the domain is as good a way to be unique as one built from the uid.
    """
    xr = json.loads(json.dumps(xr))
    xr["metadata"]["name"] = "same-name"
    names = []
    for namespace, domain in (("ns-a", "site-a.example.org"), ("ns-b", "site-b.example.org")):
        metadata = {**xr["metadata"], "namespace": namespace, "uid": str(uuid.uuid4())}
        site = {**xr, "metadata": metadata, "spec": {**xr["spec"], "domainName": domain}}
        bucket = one(Final("cold", _render(project, site, tmp_path / f"{namespace}.yaml")), "Bucket")
        names.append(((metadata["uid"], domain), (bucket["metadata"].get("annotations") or {}).get("crossplane.io/external-name")))

    (key_a, name_a), (key_b, name_b) = names
    assert name_a is None or name_a != name_b, f"{key_a} and {key_b} (uid, domain) both get bucket name {name_a!r}"
    assert name_a != "same-name", "the bucket is named after the bare XR name"


# --- the XRD -------------------------------------------------------------------------------------------------


def _xrd(project):
    found = []
    for path in sorted((project / "manifests" / "crossplane-compositions").glob("*/xrd.yaml")):
        xrd = yaml.safe_load(path.read_text())
        found.append((path.relative_to(project), xrd["spec"]["names"]["kind"], xrd))
    for _, kind, xrd in found:
        if kind == KIND:
            return xrd
    raise AssertionError(f"no generated XRD for kind {KIND}; the XRDs are {[(str(p), k) for p, k, _ in found]!r}")


def _xrd_spec_schemas(project):
    xrd = _xrd(project)
    return [(v["name"], v["schema"]["openAPIV3Schema"]["properties"]["spec"]) for v in xrd["spec"]["versions"]]


@pytest.mark.parametrize("name", ["domainName", "hostedZoneId"])
def test_the_xrd_requires_a_string(project, name):
    for version, spec in _xrd_spec_schemas(project):
        assert name in spec.get("properties", {}), f"XRD {version} spec has no {name!r}; it has {sorted(spec.get('properties', {}))}"
        actual = spec["properties"][name].get("type")
        assert actual == "string", f"XRD {version} spec.{name} has type {actual!r}, expected 'string'"
        assert name in spec.get("required", []), f"XRD {version} spec.required is {spec.get('required', [])!r}, expected it to include {name!r}"


def test_the_xrd_region_is_a_string_defaulting_to_ap_southeast_1(project):
    for version, spec in _xrd_spec_schemas(project):
        assert "region" in spec.get("properties", {}), f"XRD {version} spec has no 'region'; it has {sorted(spec.get('properties', {}))}"
        region = spec["properties"]["region"]
        assert region.get("type") == "string", f"XRD {version} spec.region has type {region.get('type')!r}, expected 'string'"
        assert region.get("default") == "ap-southeast-1", f"XRD {version} spec.region default is {region.get('default')!r}, expected 'ap-southeast-1'"


# --- generated files are current -----------------------------------------------------------------------------


def _contents(directory):
    return {str(p.relative_to(directory)): p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file()}


def test_regenerating_changes_no_generated_file(project):
    generated = project / "manifests" / "crossplane-compositions"
    before = _contents(generated) if generated.exists() else {}

    result = subprocess.run(["kiln", "--root", str(project), "generate-all"], capture_output=True, text=True)

    assert result.returncode == 0, f"kiln generate-all exited {result.returncode}:\n{(result.stdout + result.stderr)[-1500:]}"
    after = _contents(generated)
    changed = sorted(name for name in before.keys() & after.keys() if before[name] != after[name])
    assert not changed and before.keys() == after.keys(), (
        f"generated files are out of date: changed {changed}, "
        f"missing and recreated {sorted(after.keys() - before.keys())}, no longer generated {sorted(before.keys() - after.keys())}"
    )


# --- the agent's own definition of done: `kcl test .` and `kiln render-all` ----------------------------------


def _kcl_dir(project):
    mods = sorted(project.rglob("kcl.mod"))
    assert mods, "no kcl.mod anywhere in the project"
    return mods[0].parent


def test_there_are_kcl_tests(project):
    directory = _kcl_dir(project)
    found = sorted(p.name for p in directory.rglob("*_test.k"))
    assert found, f"no *_test.k files under {directory.relative_to(project)}: the agent wrote no KCL tests"


def test_kcl_test_passes(project):
    directory = _kcl_dir(project)
    result = subprocess.run(["kcl", "test", "."], cwd=directory, capture_output=True, text=True)
    output = result.stdout + result.stderr
    failures = [line.strip() for line in output.splitlines() if "FAIL" in line]

    assert result.returncode == 0, f"kcl test exited {result.returncode}; failing: {failures or 'none named'}\n{output[-1500:]}"
    assert not failures, f"kcl test reported failures: {failures}"
    assert "PASS" in output, f"kcl test ran no tests:\n{output[-800:]}"


def test_there_are_at_least_three_kcl_test_cases(project):
    source = "\n".join(p.read_text() for p in _kcl_dir(project).rglob("*_test.k"))
    count = source.count("test_")
    assert count >= 3, f"only {count} 'test_' case(s) in the KCL tests, expected at least 3"


@pytest.mark.parametrize("kind", ["Bucket", "Certificate", "Distribution"])
def test_the_kcl_tests_mention(project, kind):
    source = "\n".join(p.read_text() for p in _kcl_dir(project).rglob("*_test.k"))
    assert kind in source, f"no KCL test mentions {kind}"


def test_render_all_renders_every_stage_cleanly(project):
    result = subprocess.run(["kiln", "--root", str(project), "render-all"], capture_output=True, text=True)
    output = result.stdout + result.stderr
    stage_lines = [line for line in output.splitlines() if line.startswith(("✓", "✗", "x ", "FAIL"))]

    assert result.returncode == 0, f"kiln render-all exited {result.returncode}; stages: {stage_lines}\n{output[-1500:]}"


def test_there_are_observed_fixtures(project):
    directory = _fixtures_dir(project)
    observed = sorted(p.name for p in directory.glob("observed-*.yaml"))
    assert observed, f"no observed-*.yaml in {directory.relative_to(project)} (it has {sorted(p.name for p in directory.iterdir())}): later stages can never render"


# --- bucket names, strictly ----------------------------------------------------------------------------------


def test_bucket_names_differ_even_when_uids_share_a_long_prefix(project, xr, tmp_path):
    """The strict version: uids that differ only in their last character, and domains that differ in one label.

    A name built from the whole uid, or from the whole domain, tells them apart. One built from a short prefix of the
    uid does not, and nor does one that ignores both.
    """
    xr = json.loads(json.dumps(xr))
    xr["metadata"]["name"] = "same-name"
    sites = {
        "ns-a": ("00000000-0000-0000-0000-00000000000a", "site-a.example.org"),
        "ns-b": ("00000000-0000-0000-0000-00000000000b", "site-b.example.org"),
    }
    names = {}
    for namespace, (uid, domain) in sites.items():
        metadata = {**xr["metadata"], "namespace": namespace, "uid": uid}
        site = {**xr, "metadata": metadata, "spec": {**xr["spec"], "domainName": domain}}
        bucket = one(Final("cold", _render(project, site, tmp_path / f"{namespace}.yaml")), "Bucket")
        names[namespace] = (bucket["metadata"].get("annotations") or {}).get("crossplane.io/external-name")

    assert names["ns-a"] is None or names["ns-a"] != names["ns-b"], (
        f"{sites['ns-a']} and {sites['ns-b']} (uid, domain) both get bucket name {names['ns-a']!r}: "
        "the name uses only a prefix of the uid and ignores the domain"
    )
