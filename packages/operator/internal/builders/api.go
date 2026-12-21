/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"fmt"

	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// The cluster's CanyonOS API, as the operator's Helm chart installs it.
const (
	APIName = "canyonos-api"
	APIPort = 8080
)

// APIOTLPEndpoint is where a project's global controller sends its telemetry, for the
// CanyonOS API in namespace.
func APIOTLPEndpoint(namespace string) string {
	return fmt.Sprintf("http://%s.%s.svc:%d", APIName, namespace, APIPort)
}

// apiPeer is the CanyonOS API's pod, the one pod of its namespace that reads a
// project's Redis.
func apiPeer(namespace string) networkingv1.NetworkPolicyPeer {
	peer := namespacePeer(namespace)
	peer.PodSelector = &metav1.LabelSelector{MatchLabels: map[string]string{LabelName: APIName}}
	return peer
}
