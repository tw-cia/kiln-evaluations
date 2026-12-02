Using kiln, create a composite resource kind called `StaticWebsite`.

Consumers set these things:

- `domainName` (string, required): the custom domain the site is served on, for example `www.example.com`.
- `hostedZoneId` (string, required): the ID of the existing public Route 53 hosted zone that serves that domain.
- `region` (string, defaulting to `ap-southeast-1`): where the S3 bucket lives.

A `StaticWebsite` composes everything needed to serve the site's files over HTTPS on `domainName`.
All of these are required; a site is not working until every one of them exists:

1. **S3 bucket** in `region`, holding the site's files.
2. **S3 public access block** on that bucket, with all four settings (`blockPublicAcls`, `blockPublicPolicy`,
   `ignorePublicAcls`, `restrictPublicBuckets`) on. The bucket must not be publicly accessible.
3. **ACM certificate** for `domainName`, validated by DNS. CloudFront only accepts certificates from `us-east-1`,
   whatever `region` is.
4. **DNS validation records** in the hosted zone: one CNAME for each validation option that ACM reports for the
   certificate (not a TXT record). They can only be built once ACM has reported its validation options, so they
   appear in a later stage than the certificate.
5. **ACM certificate validation**, which waits until the certificate is issued, so the CDN is not given a
   certificate that cannot be used yet.
6. **CloudFront origin access control** for S3 (SigV4, always sign), so the CDN can read the private bucket.
7. **CloudFront distribution** with `domainName` as its alias, the issued certificate (SNI only), the bucket as its
   origin through the origin access control, HTTP redirected to HTTPS, and `index.html` as the default root object.
8. **S3 bucket policy** that lets the CloudFront service (`cloudfront.amazonaws.com`) do `s3:GetObject` on the bucket's
   objects, and only for this distribution (condition on the distribution's ARN). Without it the distribution gets
   403 for every page. It can only be built once AWS has reported the distribution's ARN.
9. **Route 53 A record** (an alias) for `domainName` in the hosted zone, pointing at the distribution's domain name.

Resources that need values AWS only reports after creating others (items 4, 5, 8 and 9, and the distribution's
certificate) belong to later stages of the composition; they are the reason your sample needs observed resources.

S3 bucket names are unique across all AWS accounts, so two `StaticWebsite`s must never end
up asking for the same bucket name, even when they have the same `metadata.name` (in
different namespaces, or in different clusters).

Write tests for KCL and run them with `kcl test .` until they pass. Add a sample `StaticWebsite` for
`kiln render` to use, with sample observed resources so that every stage of the composition renders,
including the resources that can only exist once AWS has reported on others, and run `kiln render-all`
until every stage renders cleanly. The work is done when both pass.

Later, your work will be deployed like this:

```bash
kubectl apply -f ./manifests/crossplane-compositions/staticwebsite/  # the XRD and Composition
kubectl apply -f ./manifests/functions.yaml                         # the composition functions
kubectl apply -f ./examples/                                        # the sample StaticWebsite
```

That is the whole deployable: the generated XRD and Composition, the
functions the Composition runs, and one sample `StaticWebsite` in
`examples/` that a user can apply to create one (a placeholder
`hostedZoneId` is fine; say so in a comment).

Keep the default Kiln scaffold in place and do not restructure it —
especially leave `manifests/crossplane-providers/` where it is, since
`kiln pull-crds` reads it. It is tooling, not a deployable: the cluster
already has every provider you require, so providers are never deployed.

Use the default `ClusterProviderConfig` (leave `providerConfigRef` unset
on composed resources).
