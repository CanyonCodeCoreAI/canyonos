/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
)

// A project made before the CanyonOS API sent calls straight to its agents ran an
// endpoint: a StatefulSet and headless Service named EndpointWorkload, a certificate
// named EndpointTLSName, and a replica and routing entry named EndpointAgentName in its
// Redis. The operator removes them; these names find them.
const (
	// EndpointAgentName is the endpoint's agent name in replica records and routing.
	EndpointAgentName = "endpoint"
	// WorkloadComponent is the app.kubernetes.io/name label of the endpoint's
	// StatefulSet, headless Service and pod (EndpointWorkload).
	WorkloadComponent = "endpoint"
)

// EndpointSelector selects the project's endpoint pod.
func EndpointSelector(p *canyonosv1alpha1.CanyonProject) map[string]string {
	return map[string]string{LabelName: WorkloadComponent, LabelProject: p.Name}
}
