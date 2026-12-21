/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"

	. "github.com/onsi/gomega"
	corev1 "k8s.io/api/core/v1"

	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/redisstate"
)

// replicaContract is core's replica contract
// (packages/core/canyonos_core/controller/replica_contract.json): what every
// orchestrator gives a replica and writes about it. The operator is the Kubernetes one;
// these helpers check it against the contract's `kubernetes` side.
type replicaContract struct {
	Env map[string]struct {
		Both, Image, Optional, Docker, Kubernetes []string
	}
	LLMGatewayEnv map[string]string `json:"llm_gateway_env"`
	Record        struct{ Both, Docker, Kubernetes []string }
	ReplicaID     struct {
		Examples []struct {
			Agent, UID string
			ReplicaID  string `json:"replica_id"`
		}
	} `json:"replica_id"`
}

func loadReplicaContract() replicaContract {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "core", "canyonos_core", "controller", "replica_contract.json"))
	Expect(err).NotTo(HaveOccurred())
	var contract replicaContract
	Expect(json.Unmarshal(raw, &contract)).To(Succeed())
	Expect(contract.Env).To(HaveKey("agent"), "the contract file did not parse into its fields")
	return contract
}

// expectEnvKeepsContract checks the env a pod of `kind` (agent or endpoint) is
// given, its agent's own spec.env left out: every name the contract gives that kind on
// both targets (but what its image carries) and on Kubernetes, no CANYONOS_* or LLM
// gateway variable it does not list for Kubernetes, and the gateway's values.
func expectEnvKeepsContract(kind string, env, own []corev1.EnvVar) {
	contract := loadReplicaContract()
	spec, ok := contract.Env[kind]
	Expect(ok).To(BeTrue(), "the contract has no %s", kind)
	given := map[string]corev1.EnvVar{}
	for _, variable := range env {
		given[variable.Name] = variable
	}
	for _, variable := range own {
		delete(given, variable.Name)
	}
	known := map[string]bool{}
	for _, names := range [][]string{spec.Both, spec.Optional, spec.Kubernetes} {
		for _, name := range names {
			known[name] = true
		}
	}
	for _, names := range [][]string{spec.Both, spec.Kubernetes} {
		for _, name := range names {
			Expect(given).To(HaveKey(name), "the contract gives a %s %s on Kubernetes", kind, name)
		}
	}
	for name, variable := range given {
		value, gateway := contract.LLMGatewayEnv[name]
		if strings.HasPrefix(name, "CANYONOS_") || gateway {
			Expect(known).To(HaveKey(name), "a %s gets %s, which the contract does not list for Kubernetes", kind, name)
		}
		if gateway {
			Expect(variable.Value).To(Equal(value), "a %s's %s", kind, name)
		}
	}
}

// expectRecordKeepsContract checks a replica's record in Redis has exactly the fields
// the contract lists for both targets and for Kubernetes.
func expectRecordKeepsContract(record map[string]string) {
	contract := loadReplicaContract()
	fields := make([]string, 0, len(record))
	for field := range record {
		fields = append(fields, field)
	}
	Expect(fields).To(ConsistOf(append(append([]string{}, contract.Record.Both...), contract.Record.Kubernetes...)))
}

// expectReplicaIDKeepsContract checks redisstate.ReplicaID builds each ID the contract
// gives as an example. tests/e2e/replica_contract.py checks core's replica_id against
// the same examples, so the operator and core name a replica alike.
func expectReplicaIDKeepsContract() {
	examples := loadReplicaContract().ReplicaID.Examples
	Expect(examples).NotTo(BeEmpty(), "the contract gives no replica ID examples")
	for _, example := range examples {
		Expect(redisstate.ReplicaID(example.Agent, example.UID)).To(Equal(example.ReplicaID),
			"the ID of a replica of %s with UID %s", example.Agent, example.UID)
	}
}
