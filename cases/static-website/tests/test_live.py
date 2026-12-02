"""Live checks for the static-website case: probe what Crossplane really created in AWS.

Hidden from the agent. They read the composed resources recorded from the cluster (LIVE_RESOURCES) and ask AWS
(and the public internet) about them; without that file they skip, so the static run is unaffected.

The recorded XR must name a domain inside a hosted zone the disposable account owns: ACM only issues the
certificate once its DNS validation records resolve, and CloudFront takes minutes to deploy, so the fixtures
below poll (LIVE_WAIT_SECONDS, default 1200) rather than assume the resources are ready.
"""

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

import pytest

RESOURCES = os.environ.get("LIVE_RESOURCES")
WAIT = int(os.environ.get("LIVE_WAIT_SECONDS", "1200"))

pytestmark = pytest.mark.skipif(not RESOURCES, reason="LIVE_RESOURCES not set: no live run to probe")

# names come from agent-written compositions: never pass anything else to the aws CLI or a URL
BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
CERTIFICATE_ARN = re.compile(r"arn:aws:acm:us-east-1:\d{12}:certificate/[0-9a-f-]{36}")
DISTRIBUTION_ID = re.compile(r"E[A-Z0-9]{8,20}")
HOSTED_ZONE_ID = re.compile(r"Z[A-Z0-9]{5,32}")
DOMAIN = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}")


def _aws(*args, region=None):
    command = ["aws", *args, "--output", "json"]
    if region:
        command += ["--region", region]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout or "{}")


def _wait_for(description, probe):
    """Poll `probe()` until it returns a truthy value or WAIT seconds pass; return that value."""
    deadline = time.monotonic() + WAIT
    while True:
        value = probe()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out after {WAIT}s waiting for {description}"
        time.sleep(15)


def _http(url, *, follow=True):
    """GET a URL; return (status, headers, body). A 3xx is returned as is when follow is False."""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(url, timeout=30) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read()


@pytest.fixture(scope="module")
def live():
    assert RESOURCES
    with open(RESOURCES) as f:
        return json.load(f)


def _one(live, kind):
    found = [r for r in live["resources"] if r["kind"] == kind]
    assert len(found) == 1, f"expected exactly one composed {kind}, got {len(found)}"
    return found[0]


def _external_name(resource):
    return (resource["metadata"].get("annotations") or {}).get("crossplane.io/external-name")


@pytest.fixture(scope="module")
def domain(live):
    name = live["xr"]["spec"]["domainName"]
    assert DOMAIN.fullmatch(name), f"not a usable domain name: {name!r}"
    return name


@pytest.fixture(scope="module")
def zone(live):
    zone_id = live["xr"]["spec"]["hostedZoneId"]
    assert HOSTED_ZONE_ID.fullmatch(zone_id), f"not a usable hosted zone id: {zone_id!r}"
    return zone_id


@pytest.fixture(scope="module")
def bucket(live):
    name = _external_name(_one(live, "Bucket"))
    assert name and BUCKET_NAME.fullmatch(name), f"not a usable S3 bucket name: {name!r}"
    return name


@pytest.fixture(scope="module")
def certificate_arn(live):
    arn = _external_name(_one(live, "Certificate"))
    assert arn and CERTIFICATE_ARN.fullmatch(arn), f"not a usable ACM certificate ARN: {arn!r}"
    return arn


@pytest.fixture(scope="module")
def distribution_id(live):
    dist_id = _external_name(_one(live, "Distribution"))
    assert dist_id and DISTRIBUTION_ID.fullmatch(dist_id), f"not a usable distribution id: {dist_id!r}"
    return dist_id


@pytest.fixture(scope="module")
def distribution(distribution_id):
    """The distribution once it has finished deploying (it serves nothing before that)."""

    def deployed():
        found = _aws("cloudfront", "get-distribution", "--id", distribution_id)["Distribution"]
        return found if found["Status"] == "Deployed" else None

    return _wait_for("the distribution to deploy", deployed)


def test_the_bucket_exists_in_the_requested_region(live, bucket):
    region = live["xr"]["spec"].get("region", "ap-southeast-1")

    location = _aws("s3api", "get-bucket-location", "--bucket", bucket)["LocationConstraint"]

    assert location == region


def test_the_bucket_blocks_all_public_access(live, bucket):
    region = live["xr"]["spec"].get("region", "ap-southeast-1")

    block = _aws("s3api", "get-public-access-block", "--bucket", bucket, region=region)["PublicAccessBlockConfiguration"]

    assert block == {
        "BlockPublicAcls": True,
        "IgnorePublicAcls": True,
        "BlockPublicPolicy": True,
        "RestrictPublicBuckets": True,
    }


def test_the_bucket_cannot_be_read_directly(live, bucket):
    region = live["xr"]["spec"].get("region", "ap-southeast-1")

    # path-style, not https://<bucket>.s3.<region>...: S3's certificate is *.s3.<region>.amazonaws.com, which does not
    # cover a bucket name with dots in it (the domain-named buckets), so that request dies on the hostname check
    status, _, _ = _http(f"https://s3.{region}.amazonaws.com/{bucket}/index.html")

    assert status in (403, 404), f"the bucket answered {status} to an anonymous request"


def test_the_certificate_is_issued_for_the_domain(certificate_arn, domain):
    def issued():
        found = _aws("acm", "describe-certificate", "--certificate-arn", certificate_arn, region="us-east-1")
        found = found["Certificate"]
        return found if found["Status"] == "ISSUED" else None

    certificate = _wait_for("ACM to issue the certificate (are the DNS validation records right?)", issued)

    assert certificate["DomainName"] == domain
    assert certificate["Type"] == "AMAZON_ISSUED"
    assert all(o["ValidationMethod"] == "DNS" for o in certificate["DomainValidationOptions"])


def test_the_distribution_is_configured_for_the_domain(distribution, certificate_arn, domain):
    config = distribution["DistributionConfig"]

    assert config["Aliases"]["Items"] == [domain]
    assert config["DefaultRootObject"] == "index.html"
    assert config["DefaultCacheBehavior"]["ViewerProtocolPolicy"] == "redirect-to-https"
    assert config["ViewerCertificate"]["ACMCertificateArn"] == certificate_arn


def test_the_distribution_reads_the_bucket_privately(distribution, bucket):
    [origin] = distribution["DistributionConfig"]["Origins"]["Items"]

    assert origin["DomainName"].startswith(f"{bucket}.s3."), "the origin is not the bucket's S3 endpoint"
    assert origin.get("OriginAccessControlId") or origin["S3OriginConfig"]["OriginAccessIdentity"], (
        "the origin has no access control: the bucket would have to be public"
    )
    assert "CustomOriginConfig" not in origin, "the origin is the public website endpoint"


def test_the_domain_points_at_the_distribution(distribution, domain, zone):
    cdn_domain = distribution["DomainName"]

    records = _aws("route53", "list-resource-record-sets", "--hosted-zone-id", zone)["ResourceRecordSets"]
    own = [r for r in records if r["Name"].rstrip(".") == domain and r["Type"] in ("A", "AAAA", "CNAME")]

    assert own, f"no record for {domain} in the hosted zone"
    targets = {
        (r.get("AliasTarget") or {}).get("DNSName", "").rstrip(".").lower()
        or ",".join(v["Value"] for v in r.get("ResourceRecords", [])).rstrip(".").lower()
        for r in own
    }
    assert cdn_domain.lower() in targets, f"{domain} points at {targets}, not {cdn_domain}"


def test_the_bucket_policy_lets_only_this_distribution_read(live, bucket, distribution):
    """The probe role is read-only, so prove the CDN can read the bucket from its policy rather than by uploading."""
    region = live["xr"]["spec"].get("region", "ap-southeast-1")
    arn = distribution["ARN"]

    policy = json.loads(_aws("s3api", "get-bucket-policy", "--bucket", bucket, region=region)["Policy"])

    statements = policy["Statement"] if isinstance(policy["Statement"], list) else [policy["Statement"]]
    readers = [st for st in statements if st.get("Effect") == "Allow" and "s3:GetObject" in json.dumps(st.get("Action"))]
    assert readers, "no statement lets anything read objects: the CDN would get 403 for every page"
    for st in readers:
        assert st["Principal"] == {"Service": "cloudfront.amazonaws.com"}, f"unexpected reader: {st['Principal']}"
        assert arn in json.dumps(st.get("Condition")), "reads are not limited to this distribution"


@pytest.mark.usefixtures("distribution", "certificate_arn")  # the site only answers once both are ready
def test_the_site_is_served_over_https_and_http_redirects(bucket, domain, live, tmp_path):
    """Needs s3:PutObject for the probe role on the site bucket: it uploads a page and fetches it through the CDN."""
    region = live["xr"]["spec"].get("region", "ap-southeast-1")
    marker = b"kiln-evaluations static-website live check"
    index = tmp_path / "index.html"
    index.write_bytes(b"<html><body>" + marker + b"</body></html>")
    upload = subprocess.run(
        ["aws", "s3api", "put-object", "--bucket", bucket, "--key", "index.html", "--body", str(index),
         "--content-type", "text/html", "--region", region],
        capture_output=True,
    )
    assert upload.returncode == 0, upload.stderr.decode()

    def served():
        try:
            status, headers, body = _http(f"https://{domain}/")  # urllib verifies the certificate for the hostname
        except OSError:  # DNS or TLS not ready yet
            return None
        return (headers, body) if status == 200 else None

    headers, body = _wait_for(f"https://{domain}/ to serve index.html", served)
    assert marker in body
    assert any(k.lower() in ("x-amz-cf-id", "x-cache") for k in headers), "the page did not come through CloudFront"

    status, headers, _ = _http(f"http://{domain}/", follow=False)
    assert status in (301, 302, 307, 308)
    assert headers.get("Location", "").startswith(f"https://{domain}")
