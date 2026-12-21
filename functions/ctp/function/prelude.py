"""
00-prelude - shared extractors and helpers.

The read-only logic that inspects parameters and observed state to derive
values consumed by every other section.
"""

import re
from datetime import datetime, timezone
from typing import Dict, List, Optional

# How often the k8gb bootstrap nudge Service changes while k8gb's zone is
# missing. Above the 60s negative-cache TTL of the *.elb.amazonaws.com zones,
# so each retry misses a cached NXDOMAIN, and above the 60s function response
# TTL that re-renders the XR, so no bucket is skipped. Each change costs one
# Service patch and one k8gb bootstrap reconcile.
_K8GB_NUDGE_INTERVAL_SECONDS = 120


def stamp(resource_dict: dict, config: Dict, aws_tags: bool = False,
          resource_tag: str = "") -> None:
    """Stamp a resource with the control plane's identity.

    AWS managed resources that accept native tags (S3 Bucket, IAM
    Role/Policy/OIDC Provider, EKS Cluster/NodeGroup, EIP) carry the control
    plane's identity in `spec.forProvider.tags`:
    `upbound.io/ctp-id` is the control plane's `id` and `upbound.io/ctp-resource`
    is the logical resource name. AWS assigns most identifiers itself, so these
    tags are the only way a stateless bootstrap can find these resources again
    and import them instead of creating duplicates. An untagged resource is not
    importable.
    """
    # No reconcile timestamp here: with realtime compositions (the Crossplane v2
    # default) a value that changes on every run makes each reconcile trigger
    # the next, and providers can't add their finalizers.
    if aws_tags:
        fp = resource_dict.setdefault("spec", {}).setdefault("forProvider", {})
        tags = fp.setdefault("tags", {})
        if config.get("ctp_id"):
            tags["upbound.io/ctp-id"] = config["ctp_id"]
        if resource_tag:
            tags["upbound.io/ctp-resource"] = resource_tag


def lb_service_gate_policies(config: Dict) -> List[str]:
    """managementPolicies of an Object gating teardown on a LoadBalancer
    Service: it never changes the Service, but its Delete waits until the
    Service, and so its NLB, is gone. Provision/ObserveOnly never delete."""
    if config.get("management_mode") in ("Provision", "ObserveOnly"):
        return ["Observe"]
    return ["Observe", "Delete"]


def check_license_conflict(xr: Dict, license_param: Optional[Dict],
                           all_ctps: List[Dict]) -> str:
    """Return namespace/name of the other ControlPlane that owns the license
    secret (namespace/name pair) this XR requests, or "" if this XR owns it.
    A holder (status.controlplane.license, the Secret its installed license
    comes from) outranks any XR that is not, so a same-second tie or a reset
    creationTimestamp never hands a held license to a second XR; otherwise the
    oldest requester owns it. Compose keeps a license an XR already has
    installed, so the guard never strips a live one. A terminating
    ControlPlane holds no claim, so a replacement need not wait out its
    teardown."""
    if not license_param or not all_ctps:
        return ""

    def secret_key(lic: Dict) -> str:
        ref = lic.get("secretRef", {})
        return f"{ref.get('namespace', 'default')}/{ref.get('name', '')}"

    def identity(obj: Dict) -> tuple:
        meta = obj.get("metadata", {})
        return (meta.get("namespace", ""), meta.get("name", ""))

    my_key = secret_key(license_param)

    def on_secret(lic: Dict) -> bool:
        return bool(lic.get("secretRef", {}).get("name")) and secret_key(lic) == my_key

    def holds(obj: Dict) -> bool:
        return on_secret(obj.get("status", {}).get("controlplane", {}).get("license") or {})

    def claim_order(obj: Dict) -> tuple:
        # Holders first, then the oldest (a missing creationTimestamp sorts
        # last); namespace/name breaks ties.
        ts = obj.get("metadata", {}).get("creationTimestamp") or ""
        return (not holds(obj), ts == "", ts, identity(obj))

    ahead = []
    for ctp in all_ctps:
        if identity(ctp) == identity(xr) or ctp.get("metadata", {}).get("deletionTimestamp"):
            continue
        requested = ctp.get("spec", {}).get("parameters", {}).get("license") or {}
        if (on_secret(requested) or holds(ctp)) and claim_order(ctp) < claim_order(xr):
            ahead.append(ctp)
    return "/".join(identity(min(ahead, key=claim_order))) if ahead else ""


def extract_oidc_info(backup: Dict, observed: Dict) -> tuple:
    """Extract (oidc_url, cluster_arn, oidc_host, account_id) from the composed
    EKS XR's status.eks. Returns empty strings until the EKS XR surfaces those
    typed fields (configuration-aws-eks v2.0.2+)."""
    if backup.get("enabled") != "yes":
        return "", "", "", ""

    obs = observed.get("eks-cluster")
    if not obs:
        return "", "", "", ""

    res = obs.resource if hasattr(obs, "resource") else obs
    eks_status = res.get("status", {}).get("eks", {})
    oidc_url = eks_status.get("oidcIssuerUrl", "")
    cluster_arn = eks_status.get("clusterArn", "")

    oidc_host = oidc_url.replace("https://", "") if oidc_url else ""

    account_id = ""
    if cluster_arn:
        parts = cluster_arn.split(":")
        if len(parts) >= 5:
            account_id = parts[4]

    return oidc_url, cluster_arn, oidc_host, account_id


def is_release_deployed(observed: Dict, name: str) -> bool:
    """True when the observed Helm Release has atProvider.state == 'deployed'."""
    obs = observed.get(name)
    if not obs:
        return False

    res = obs.resource if hasattr(obs, "resource") else obs
    state = res.get("status", {}).get("atProvider", {}).get("state", "")
    return state == "deployed"


def is_resource_ready(observed: Dict, name: str) -> bool:
    """True when the observed composed resource reports Ready=True. Generic
    condition check used to chain any MR/Object on another's readiness."""
    obs = observed.get(name)
    if not obs:
        return False

    res = obs.resource if hasattr(obs, "resource") else obs
    for cond in res.get("status", {}).get("conditions", []):
        if cond.get("type") == "Ready" and cond.get("status") == "True":
            return True
    return False


def extract_cluster_identity(observed: Dict) -> tuple:
    """Extract (cluster_name, account_id, region) from the composed EKS XR's
    status.eks.clusterArn (configuration-aws-eks v2.0.2+). Unlike
    extract_oidc_info this is not gated on backup - the k8gb add-ons need the
    cluster name/account for Pod Identity regardless of backup. Returns empty
    strings until the EKS XR surfaces clusterArn."""
    obs = observed.get("eks-cluster")
    if not obs:
        return "", "", ""

    res = obs.resource if hasattr(obs, "resource") else obs
    cluster_arn = res.get("status", {}).get("eks", {}).get("clusterArn", "")
    # arn:aws:eks:<region>:<account>:cluster/<name>
    parts = cluster_arn.split(":") if cluster_arn else []
    if len(parts) < 6 or "/" not in parts[5]:
        return "", "", ""
    region = parts[3]
    account_id = parts[4]
    cluster_name = parts[5].split("/", 1)[1]
    return cluster_name, account_id, region


def is_knative_serving_ready(observed: Dict) -> bool:
    """True when the KnativeServing CR reports Ready=True in its embedded
    manifest status (provider-kubernetes Object)."""
    obs = observed.get("knative-serving-cr")
    if not obs:
        return False

    res = obs.resource if hasattr(obs, "resource") else obs
    manifest_status = res.get("status", {}).get("atProvider", {}).get("manifest", {}).get("status", {})
    for cond in manifest_status.get("conditions", []):
        if cond.get("type") == "Ready" and cond.get("status") == "True":
            return True
    return False


def is_license_applied(observed: Dict) -> bool:
    """True when the License Object reports Ready=True (license accepted)."""
    obs = observed.get("uxp-license")
    if not obs:
        return False

    res = obs.resource if hasattr(obs, "resource") else obs
    for cond in res.get("status", {}).get("conditions", []):
        if cond.get("type") == "Ready" and cond.get("status") == "True":
            return True
    return False


def get_installed_license(observed: Dict) -> Optional[Dict]:
    """The license param ({"secretRef": {name, namespace}}) this XR already has
    installed, read from the observed uxp-license-secret Object's
    spec.references[].patchesFrom, or None."""
    obs = observed.get("uxp-license-secret")
    if not obs:
        return None
    res = obs.resource if hasattr(obs, "resource") else obs
    for ref in res.get("spec", {}).get("references", []):
        pf = ref.get("patchesFrom", {})
        if pf.get("name"):
            return {"secretRef": {"name": pf["name"], "namespace": pf.get("namespace", "default")}}
    return None


def build_manager_args(vpa: Optional[Dict], knative: Optional[Dict],
                       vpa_ready: bool, knative_ready: bool,
                       features_licensed: bool) -> List[str]:
    """Assemble the upbound.manager.args list for the UXP Helm Release based on
    which optional features are enabled, deployed, and licensed."""
    args: List[str] = []

    if vpa and vpa.get("enabled") == "yes" and vpa_ready and features_licensed:
        args.append("--enable-provider-vpa")

    if knative and knative.get("enabled") == "yes" and knative_ready and features_licensed:
        args.append("--enable-knative-runtime")

    return args


def extract_bucket_name(location: str) -> str:
    """Extract the bucket name from an S3 ARN (arn:aws:s3:::name)."""
    if not location:
        return ""
    match = re.match(r"^arn:aws:s3:::([a-z0-9][a-z0-9.-]*[a-z0-9])$", location)
    return match.group(1) if match else ""


def extract_vpc_id(observed: Dict) -> str:
    """The VPC ID from the composed Network XR's status.vpcId. Passed to the
    AWS Load Balancer Controller so it skips IMDS-based VPC discovery, which
    fails with a 401 for pods under EKS IMDSv2 hop limits and crashloops the
    controller."""
    obs = observed.get("network")
    if not obs:
        return ""
    res = obs.resource if hasattr(obs, "resource") else obs
    return res.get("status", {}).get("vpcId", "")


def derive_k8gb_geo_tag(k8gb_param: Optional[Dict], region: str,
                        id_val: str) -> str:
    """The k8gb clusterGeoTag, unique per control plane. Defaults to
    aws-<region>-<id> (a bare aws-<region> collides when two CPs share a
    region); an explicit clusterGeoTag param overrides it."""
    tag = (k8gb_param or {}).get("clusterGeoTag")
    return tag if tag else f"aws-{region}-{id_val}"


def derive_k8gb_ext_geo_tags(id_val: str, dns_zone: str, my_tag: str,
                             all_ctps: List[Dict]) -> str:
    """Comma-separated geo tags of same-cloud peer control planes that have
    k8gb enabled on the same dnsZone. Cross-cloud peers are injected by the
    fleet layer (FleetGslb) and are out of scope here; empty is fine for a
    single-cluster start."""
    tags = set()
    for ctp in all_ctps:
        c_params = ctp.get("spec", {}).get("parameters", {})
        c_id = c_params.get("id", "")
        if not c_id or c_id == id_val:
            continue
        c_k8gb = c_params.get("k8gb", {}) or {}
        if c_k8gb.get("enabled") != "yes" or c_k8gb.get("dnsZone") != dns_zone:
            continue
        c_tag = derive_k8gb_geo_tag(c_k8gb, c_params.get("region", ""), c_id)
        if c_tag and c_tag != my_tag:
            tags.add(c_tag)
    return ",".join(sorted(tags))


def extract_coredns_endpoint(observed: Dict) -> str:
    """The k8gb CoreDNS LoadBalancer endpoint (hostname or IP) read from the
    observe-only Object on the child CoreDNS Service. Empty until the NLB is
    provisioned."""
    obs = observed.get("k8gb-coredns-observe")
    if not obs:
        return ""
    res = obs.resource if hasattr(obs, "resource") else obs
    ingress = (res.get("status", {})
                  .get("atProvider", {})
                  .get("manifest", {})
                  .get("status", {})
                  .get("loadBalancer", {})
                  .get("ingress", []))
    if not ingress:
        return ""
    first = ingress[0]
    return first.get("hostname") or first.get("ip") or ""


def is_k8gb_zone_empty(observed: Dict) -> bool:
    """True when the observe-only Object has read k8gb's zone ConfigMap and it
    has no data yet, i.e. k8gb has not written its zone config. False until the
    ConfigMap has been observed."""
    obs = observed.get("k8gb-zone-delegation-observe")
    if not obs:
        return False
    res = obs.resource if hasattr(obs, "resource") else obs
    manifest = res.get("status", {}).get("atProvider", {}).get("manifest", {})
    return bool(manifest) and not manifest.get("data")


def has_observed_manifest(observed: Dict, name: str) -> bool:
    """True when the observed provider-kubernetes Object has read its child
    resource, i.e. status.atProvider.manifest is non-empty."""
    obs = observed.get(name)
    if not obs:
        return False
    res = obs.resource if hasattr(obs, "resource") else obs
    return bool(res.get("status", {}).get("atProvider", {}).get("manifest"))


def build_k8gb_nudge_annotations(nudging: bool, now: datetime) -> Dict[str, str]:
    """Annotations of the k8gb bootstrap nudge Service (k8gb.py, #24). While
    nudging, upbound.io/k8gb-bootstrap-nudge is the start of the
    _K8GB_NUDGE_INTERVAL_SECONDS bucket holding `now` (aware UTC), so the
    Service changes once per bucket; idle omits it."""
    annotations = {"upbound.io/k8gb-bootstrap": "nudging" if nudging else "idle"}
    if nudging:
        start = (int(now.timestamp())
                 // _K8GB_NUDGE_INTERVAL_SECONDS * _K8GB_NUDGE_INTERVAL_SECONDS)
        annotations["upbound.io/k8gb-bootstrap-nudge"] = datetime.fromtimestamp(
            start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return annotations


def public_subnet_count(network_param: Dict) -> int:
    """Number of public subnets the CoreDNS NLB will span; one EIP is pinned
    per public subnet. Defaults to 3 (network._default_subnets) when the caller
    supplies no explicit subnet list."""
    subnets = network_param.get("subnets")
    if not subnets:
        return 3
    # An explicit subnets list with zero "type: public" entries returns 0, which
    # withholds the k8gb Release - an internet-facing CoreDNS NLB needs a public subnet.
    return sum(1 for s in subnets if s.get("type") == "public")


def extract_k8gb_eips(observed: Dict, count: int) -> list:
    """Allocated CoreDNS EIPs, in stable index order. Returns
    [{"allocationId", "publicIp"}, ...] for each k8gb-eip-<i> whose EIP MR has
    both fields under status.atProvider; entries still allocating are omitted."""
    result = []
    for i in range(count):
        obs = observed.get(f"k8gb-eip-{i}")
        if not obs:
            continue
        res = obs.resource if hasattr(obs, "resource") else obs
        at = res.get("status", {}).get("atProvider", {})
        alloc = at.get("allocationId")
        ip = at.get("publicIp")
        if alloc and ip:
            result.append({"allocationId": alloc, "publicIp": ip})
    return result


def get_nodegroup_actual_type(observed: Dict) -> str:
    """Return the running node-group instance type reported by the composed EKS
    XR's status.eks.nodeGroup.instanceType, or "" until the XR surfaces it
    (configuration-aws-eks v2.0.2+)."""
    obs = observed.get("eks-cluster")
    if not obs:
        return ""

    res = obs.resource if hasattr(obs, "resource") else obs
    node_group = res.get("status", {}).get("eks", {}).get("nodeGroup", {})
    return node_group.get("instanceType", "")
