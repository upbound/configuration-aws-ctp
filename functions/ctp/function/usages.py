"""04-usages — deletion-order Usage guards.

Base guards: the UXP Release must finish uninstalling before the EKS cluster is
deleted, and the EKS cluster must be fully gone before the VPC/subnets are
removed.

Add-on guards: every child-cluster Release/Object added by an add-on (LB
controller, k8gb, ArgoCD) also gets an `of: EKS, by: <resource>` guard, so it
finishes uninstalling before the EKS cluster/kubeconfig is torn out from under
it (otherwise the child Objects orphan-finalize). Emitted only when the add-on
is enabled.

Load-balancer teardown order: Kubernetes Services of type LoadBalancer own AWS
NLBs, target groups and security groups in the VPC, which only the AWS Load
Balancer Controller removes (Service finalizer). Every controller must still be
running, with its IAM permissions, while the objects it finalizes are deleted,
or the cloud resources stay behind and block the VPC delete:

  argocd Gateway -> Envoy proxy Service gate, EnvoyProxy, GatewayClass
    -> Envoy Gateway Release -> LB controller Release
    -> LB controller IAM/Pod Identity -> EKS
  k8gb CoreDNS Service gate, k8gb Release -> LB controller Release, CoreDNS EIPs
"""

from crossplane.function import resource

from .prelude import stamp


_HELM_RELEASE = "helm.m.crossplane.io/v1beta1"
_K8S_OBJECT = "kubernetes.m.crossplane.io/v1alpha1"


def _emit_usage(rsp, id_val, cr_name, of_ref, by_ref, reason, config):
    """Emit an `of: <of_ref>, by: <by_ref>` Usage. Each ref is a tuple
    (apiVersion, kind, name); both live in the XR's namespace."""
    of_api_version, of_kind, of_name = of_ref
    by_api_version, by_kind, by_name = by_ref
    usage = {
        "apiVersion": "protection.crossplane.io/v1beta1",
        "kind": "Usage",
        "metadata": {
            "name": f"{id_val}-{cr_name}",
            "namespace": config["namespace"],
            "annotations": {
                "crossplane.io/composition-resource-name": cr_name
            }
        },
        "spec": {
            "of": {
                "apiVersion": of_api_version,
                "kind": of_kind,
                "resourceRef": {
                    "name": of_name,
                    "namespace": config["namespace"]
                }
            },
            "by": {
                "apiVersion": by_api_version,
                "kind": by_kind,
                "resourceRef": {"name": by_name}
            },
            "reason": reason,
            "replayDeletion": True
        }
    }
    stamp(usage, config)
    resource.update(rsp.desired.resources[cr_name], usage)


def _emit_eks_usage(rsp, id_val, cr_name, by_api_version, by_kind, by_name,
                    reason, config):
    """Emit an `of: EKS, by: <resource>` Usage guarding a child-cluster
    resource against premature EKS deletion."""
    _emit_usage(rsp, id_val, cr_name,
                ("aws.platform.upbound.io/v1alpha1", "EKS", id_val),
                (by_api_version, by_kind, by_name), reason, config)


def add_usage_resources(rsp, id_val, config, k8gb_enabled=False,
                        argocd_enabled=False, k8gb_eip_count=0,
                        k8gb_nudge=False):
    usage_release_eks = {
        "apiVersion": "protection.crossplane.io/v1beta1",
        "kind": "Usage",
        "metadata": {
            "name": f"{id_val}-usage-release-eks",
            "namespace": config["namespace"],
            "annotations": {
                "crossplane.io/composition-resource-name": "usage-release-eks"
            }
        },
        "spec": {
            "of": {
                "apiVersion": "aws.platform.upbound.io/v1alpha1",
                "kind": "EKS",
                "resourceRef": {
                    "name": id_val,
                    "namespace": config["namespace"]
                }
            },
            "by": {
                "apiVersion": "helm.m.crossplane.io/v1beta1",
                "kind": "Release",
                "resourceRef": {
                    "name": f"{id_val}-uxp"
                }
            },
            "reason": "UXP Helm Release must finish uninstalling before the EKS cluster is deleted",
            "replayDeletion": True
        }
    }

    usage_eks_network = {
        "apiVersion": "protection.crossplane.io/v1beta1",
        "kind": "Usage",
        "metadata": {
            "name": f"{id_val}-usage-eks-network",
            "namespace": config["namespace"],
            "annotations": {
                "crossplane.io/composition-resource-name": "usage-eks-network"
            }
        },
        "spec": {
            "of": {
                "apiVersion": "aws.platform.upbound.io/v1alpha1",
                "kind": "Network",
                "resourceRef": {
                    "name": id_val,
                    "namespace": config["namespace"]
                }
            },
            "by": {
                "apiVersion": "aws.platform.upbound.io/v1alpha1",
                "kind": "EKS",
                "resourceRef": {
                    "name": id_val
                }
            },
            "reason": "EKS cluster must be fully deleted before VPC/subnets are removed",
            "replayDeletion": True
        }
    }

    stamp(usage_release_eks, config)
    stamp(usage_eks_network, config)
    resource.update(rsp.desired.resources["usage-release-eks"], usage_release_eks)
    resource.update(rsp.desired.resources["usage-eks-network"], usage_eks_network)

    gateway_enabled = k8gb_enabled or argocd_enabled

    if gateway_enabled:
        _emit_eks_usage(
            rsp, id_val, "usage-lbcontroller-eks",
            "helm.m.crossplane.io/v1beta1", "Release",
            f"{id_val}-lb-controller",
            "AWS Load Balancer Controller Release must finish uninstalling before the EKS cluster is deleted",
            config)
        _emit_eks_usage(
            rsp, id_val, "usage-envoy-gateway-eks",
            "helm.m.crossplane.io/v1beta1", "Release",
            f"{id_val}-envoy-gateway",
            "Envoy Gateway Release must finish uninstalling before the EKS cluster is deleted",
            config)
        for cr_name in ("envoy-proxy-config", "gateway-class"):
            _emit_eks_usage(
                rsp, id_val, f"usage-{cr_name}-eks",
                "kubernetes.m.crossplane.io/v1alpha1", "Object",
                f"{id_val}-{cr_name}",
                f"Envoy Gateway {cr_name} Object must be removed before the EKS cluster is deleted",
                config)

        lb_release = (_HELM_RELEASE, "Release", f"{id_val}-lb-controller")
        eg_release = (_HELM_RELEASE, "Release", f"{id_val}-envoy-gateway")

        # The controller needs its IAM permissions until it has deleted the last
        # NLB/target group/security group: detaching its policy first leaves the
        # Service finalizers stuck and the load balancers in the VPC.
        for cr_name, api_version, kind, name in (
                ("lb-controller-pia", "eks.aws.m.upbound.io/v1beta1",
                 "PodIdentityAssociation", f"{id_val}-lb-controller-pia"),
                ("lb-controller-attach", "iam.aws.m.upbound.io/v1beta1",
                 "RolePolicyAttachment", f"{id_val}-lb-controller-attach"),
                ("lb-controller-role", "iam.aws.m.upbound.io/v1beta1",
                 "Role", f"{id_val}-lb-controller"),
                ("lb-controller-policy", "iam.aws.m.upbound.io/v1beta1",
                 "Policy", f"{id_val}-lb-controller")):
            _emit_usage(
                rsp, id_val, f"usage-{cr_name}-release",
                (api_version, kind, name), lb_release,
                f"AWS Load Balancer Controller needs its {kind} until it has deleted its load balancers",
                config)

        # The controller must outlive Envoy Gateway, which deletes the proxy
        # Services (NLBs) of its Gateways.
        _emit_usage(
            rsp, id_val, "usage-lbcontroller-envoy-gateway",
            lb_release, eg_release,
            "AWS Load Balancer Controller must outlive Envoy Gateway so it deletes the Envoy proxy NLB",
            config)
        # Envoy Gateway must outlive its GatewayClass and EnvoyProxy: it removes
        # the GatewayClass finalizer, which nothing else does.
        for cr_name in ("gateway-class", "envoy-proxy-config"):
            _emit_usage(
                rsp, id_val, f"usage-envoy-gateway-{cr_name}",
                eg_release, (_K8S_OBJECT, "Object", f"{id_val}-{cr_name}"),
                f"Envoy Gateway must outlive its {cr_name} Object so it can finalize it",
                config)

    if k8gb_enabled:
        _emit_eks_usage(
            rsp, id_val, "usage-k8gb-eks",
            "helm.m.crossplane.io/v1beta1", "Release",
            f"{id_val}-k8gb",
            "k8gb Release must finish uninstalling before the EKS cluster is deleted",
            config)
        # The CoreDNS Service gate Object also guards the EKS cluster so it does
        # not orphan-finalize when the cluster/kubeconfig is torn out first.
        _emit_eks_usage(
            rsp, id_val, "usage-k8gb-coredns-eks",
            "kubernetes.m.crossplane.io/v1alpha1", "Object",
            f"{id_val}-k8gb-coredns",
            "k8gb CoreDNS observe Object must be removed before the EKS cluster is deleted",
            config)
        _emit_eks_usage(
            rsp, id_val, "usage-k8gb-zone-delegation-eks",
            "kubernetes.m.crossplane.io/v1alpha1", "Object",
            f"{id_val}-k8gb-zone-delegation",
            "k8gb zone ConfigMap observe Object must be removed before the EKS cluster is deleted",
            config)
        if k8gb_nudge:
            _emit_eks_usage(
                rsp, id_val, "usage-k8gb-bootstrap-nudge-eks",
                "kubernetes.m.crossplane.io/v1alpha1", "Object",
                f"{id_val}-k8gb-bootstrap-nudge",
                "k8gb bootstrap nudge Object must be removed before the EKS cluster is deleted",
                config)

        # The controller must outlive the k8gb Release, whose uninstall deletes
        # the CoreDNS Service; the gate below waits for the NLB itself.
        lbc_k8gb_usage = {
            "apiVersion": "protection.crossplane.io/v1beta1",
            "kind": "Usage",
            "metadata": {
                "name": f"{id_val}-usage-lbcontroller-k8gb",
                "namespace": config["namespace"],
                "annotations": {
                    "crossplane.io/composition-resource-name": "usage-lbcontroller-k8gb"
                }
            },
            "spec": {
                "of": {
                    "apiVersion": "helm.m.crossplane.io/v1beta1",
                    "kind": "Release",
                    "resourceRef": {"name": f"{id_val}-lb-controller"}
                },
                "by": {
                    "apiVersion": "helm.m.crossplane.io/v1beta1",
                    "kind": "Release",
                    "resourceRef": {"name": f"{id_val}-k8gb"}
                },
                "reason": "AWS Load Balancer Controller must outlive the k8gb Release so it deletes the CoreDNS NLB (and frees its EIPs) before the controller is removed",
                "replayDeletion": True
            }
        }
        stamp(lbc_k8gb_usage, config)
        resource.update(rsp.desired.resources["usage-lbcontroller-k8gb"], lbc_k8gb_usage)

        # Each CoreDNS Elastic IP must outlive the k8gb Release: releasing an
        # EIP still associated with the live NLB fails. of: EIP, by: Release.
        for i in range(k8gb_eip_count):
            usage = {
                "apiVersion": "protection.crossplane.io/v1beta1",
                "kind": "Usage",
                "metadata": {
                    "name": f"{id_val}-usage-k8gb-eip-{i}-release",
                    "namespace": config["namespace"],
                    "annotations": {
                        "crossplane.io/composition-resource-name": f"usage-k8gb-eip-{i}-release"
                    }
                },
                "spec": {
                    "of": {
                        "apiVersion": "ec2.aws.m.upbound.io/v1beta1",
                        "kind": "EIP",
                        "resourceRef": {
                            "name": f"{id_val}-k8gb-eip-{i}",
                            "namespace": config["namespace"]
                        }
                    },
                    "by": {
                        "apiVersion": "helm.m.crossplane.io/v1beta1",
                        "kind": "Release",
                        "resourceRef": {"name": f"{id_val}-k8gb"}
                    },
                    "reason": "CoreDNS Elastic IP must be released only after the k8gb Release (and its NLB) is gone",
                    "replayDeletion": True
                }
            }
            stamp(usage, config)
            resource.update(rsp.desired.resources[f"usage-k8gb-eip-{i}-release"], usage)

        # The k8gb Release does not wait for its uninstall, so the CoreDNS
        # Service gate is what finishes deleting only once the controller has
        # removed the NLB (Service finalizer) and disassociated its EIPs.
        coredns_gate = (_K8S_OBJECT, "Object", f"{id_val}-k8gb-coredns")
        _emit_usage(
            rsp, id_val, "usage-lbcontroller-k8gb-coredns",
            (_HELM_RELEASE, "Release", f"{id_val}-lb-controller"), coredns_gate,
            "AWS Load Balancer Controller must outlive the k8gb CoreDNS Service so it deletes its NLB",
            config)
        for i in range(k8gb_eip_count):
            _emit_usage(
                rsp, id_val, f"usage-k8gb-eip-{i}-coredns",
                ("ec2.aws.m.upbound.io/v1beta1", "EIP", f"{id_val}-k8gb-eip-{i}"),
                coredns_gate,
                "CoreDNS Elastic IP must be released only after the CoreDNS Service (and its NLB) is gone",
                config)

    if argocd_enabled:
        _emit_eks_usage(
            rsp, id_val, "usage-argocd-eks",
            "helm.m.crossplane.io/v1beta1", "Release",
            f"{id_val}-argocd",
            "ArgoCD Release must finish uninstalling before the EKS cluster is deleted",
            config)
        # Every child-cluster ArgoCD Object also guards the EKS cluster.
        for cr_name in ("argocd-issuer", "argocd-cert", "argocd-gateway",
                        "argocd-httproute", "argocd-app"):
            _emit_eks_usage(
                rsp, id_val, f"usage-{cr_name}-eks",
                "kubernetes.m.crossplane.io/v1alpha1", "Object",
                f"{id_val}-{cr_name}",
                f"ArgoCD {cr_name} Object must be removed before the EKS cluster is deleted",
                config)

        # The Gateway goes first, while Envoy Gateway still runs with its
        # GatewayClass and EnvoyProxy: without the EnvoyProxy's NLB annotations
        # the proxy Service falls back to an in-tree Classic ELB.
        gateway = (_K8S_OBJECT, "Object", f"{id_val}-argocd-gateway")
        for cr_name in ("gateway-class", "envoy-proxy-config",
                        "argocd-gateway-service"):
            _emit_usage(
                rsp, id_val, f"usage-{cr_name}-argocd-gateway",
                (_K8S_OBJECT, "Object", f"{id_val}-{cr_name}"), gateway,
                f"The ArgoCD Gateway must be removed before its {cr_name} Object",
                config)
        # The proxy Service Object finishes deleting only once the controller
        # has removed the NLB and its security groups (Service finalizer).
        _emit_usage(
            rsp, id_val, "usage-lbcontroller-argocd-gateway-service",
            (_HELM_RELEASE, "Release", f"{id_val}-lb-controller"),
            (_K8S_OBJECT, "Object", f"{id_val}-argocd-gateway-service"),
            "AWS Load Balancer Controller must outlive the ArgoCD Gateway's Envoy proxy Service so it deletes its NLB",
            config)
