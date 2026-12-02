/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
)

// ProjectPodsComponent is the app.kubernetes.io/name label of the project's
// NetworkPolicy for its own pods (PodsPolicyName).
const ProjectPodsComponent = "canyonos-pods"

// PodsNetworkPolicy admits each of the project's pods only the project's own pods, the
// operator and the cluster dashboard's API (when there is one), on any port: with
// several projects in one namespace, one project's pods reach no other's.
//
// NetworkPolicies add up: a pod any policy selects takes what any of them admits, and
// a pod none selects takes anything. So the endpoint's pod is selected only when
// another policy in the namespace already selects it (endpointIsolated): then its own
// project's replicas still reach it (they send it each call's result), and callers
// reach it as that policy allows. Selected while no other policy is, it would take
// nothing from an ingress controller or another namespace, which it does now.
func PodsNetworkPolicy(
	p *canyonosv1alpha1.CanyonProject, operatorNamespace, dashboardNamespace string, endpointIsolated bool,
) *networkingv1.NetworkPolicy {
	own := map[string]string{LabelProject: p.Name}
	selector := metav1.LabelSelector{MatchLabels: own}
	if !endpointIsolated {
		selector.MatchExpressions = []metav1.LabelSelectorRequirement{{
			Key: LabelName, Operator: metav1.LabelSelectorOpNotIn, Values: []string{WorkloadComponent},
		}}
	}
	peers := []networkingv1.NetworkPolicyPeer{
		{PodSelector: &metav1.LabelSelector{MatchLabels: own}},
		namespacePeer(operatorNamespace),
	}
	if dashboardNamespace != "" {
		peers = append(peers, dashboardAPIPeer(dashboardNamespace))
	}
	return &networkingv1.NetworkPolicy{
		ObjectMeta: metav1.ObjectMeta{
			Name: PodsPolicyName(p.Name), Namespace: p.Namespace, Labels: ProjectLabels(p, ProjectPodsComponent),
		},
		Spec: networkingv1.NetworkPolicySpec{
			PodSelector: selector,
			PolicyTypes: []networkingv1.PolicyType{networkingv1.PolicyTypeIngress},
			Ingress:     []networkingv1.NetworkPolicyIngressRule{{From: peers}},
		},
	}
}

// LegacyClaim is the disk a StatefulSet named `workload` made for its first pod from
// its volume claim template named `volume`: data-<workload>-0.
func LegacyClaim(volume, workload string) string {
	return volume + "-" + workload + "-0"
}

// UseClaim mounts the existing PersistentVolumeClaim `claim` in place of the
// StatefulSet's volume claim template: a project made when a namespace ran one project
// keeps the disk its Redis or a database wrote, which a StatefulSet of its new name
// would not find. Nothing when claim is empty.
func UseClaim(statefulSet *appsv1.StatefulSet, claim string) {
	if claim == "" || len(statefulSet.Spec.VolumeClaimTemplates) == 0 {
		return
	}
	volume := statefulSet.Spec.VolumeClaimTemplates[0].Name
	statefulSet.Spec.VolumeClaimTemplates = nil
	statefulSet.Spec.PersistentVolumeClaimRetentionPolicy = nil
	pod := &statefulSet.Spec.Template.Spec
	pod.Volumes = append(pod.Volumes, corev1.Volume{Name: volume, VolumeSource: corev1.VolumeSource{
		PersistentVolumeClaim: &corev1.PersistentVolumeClaimVolumeSource{ClaimName: claim},
	}})
}

// ClaimInUse is the PersistentVolumeClaim a StatefulSet mounts in place of a volume
// claim template (UseClaim), or "".
func ClaimInUse(statefulSet *appsv1.StatefulSet) string {
	if len(statefulSet.Spec.VolumeClaimTemplates) > 0 {
		return ""
	}
	for _, volume := range statefulSet.Spec.Template.Spec.Volumes {
		if volume.PersistentVolumeClaim != nil {
			return volume.PersistentVolumeClaim.ClaimName
		}
	}
	return ""
}
