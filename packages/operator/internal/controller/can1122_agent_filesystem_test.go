/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"fmt"

	"github.com/alicebob/miniredis/v2"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"github.com/redis/go-redis/v9"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
)

// A replica's code can write only to a size-capped /tmp; the rest of its
// filesystem, its /app included, is read-only.
var _ = Describe("CanyonAgent replica filesystem", func() {
	ctx := context.Background()
	var namespace string
	var counter int
	reconciler := &CanyonAgentReconciler{}

	BeforeEach(func() {
		rdb := redis.NewClient(&redis.Options{Addr: miniredis.RunT(GinkgoT()).Addr()})
		reconciler.Client = k8sClient
		reconciler.Scheme = k8sClient.Scheme()
		reconciler.APIReader = k8sClient
		reconciler.RedisFor = func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
			return rdb, nil
		}
		reconciler.RedisLogin = nil
		counter++
		namespace = fmt.Sprintf("can1122-%d", counter)
		Expect(k8sClient.Create(ctx, &corev1.Namespace{
			ObjectMeta: metav1.ObjectMeta{Name: namespace},
		})).To(Succeed())
	})

	// agentPod reconciles a fresh agent of a project whose Redis is ready, and returns
	// the pod template of the StatefulSet the operator runs its replicas with.
	agentPod := func() corev1.PodSpec {
		project := validProject(testProjectName)
		project.Namespace = namespace
		Expect(k8sClient.Create(ctx, project)).To(Succeed())
		setCondition(&project.Status.Conditions, project.Generation, ConditionRedisReady, true, "", "")
		Expect(k8sClient.Status().Update(ctx, project)).To(Succeed())
		Expect(k8sClient.Create(ctx, builders.RedisStatefulSet(project, "redis:test", "1"))).To(Succeed())

		agent := validAgent(testAgentName)
		agent.Namespace = namespace
		Expect(k8sClient.Create(ctx, agent)).To(Succeed())
		_, err := reconciler.Reconcile(ctx, reconcile.Request{
			NamespacedName: client.ObjectKey{Namespace: namespace, Name: testAgentName},
		})
		Expect(err).NotTo(HaveOccurred())

		statefulSet := &appsv1.StatefulSet{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, statefulSet)).
			To(Succeed())
		Expect(statefulSet.Spec.Template.Spec.Containers).NotTo(BeEmpty())
		return statefulSet.Spec.Template.Spec
	}

	It("runs every replica container with a read-only root filesystem", func() {
		pod := agentPod()
		for _, container := range pod.Containers {
			security := container.SecurityContext
			Expect(security).NotTo(BeNil(), "container %q has no securityContext", container.Name)
			Expect(security.ReadOnlyRootFilesystem).NotTo(BeNil(),
				"container %q does not set readOnlyRootFilesystem", container.Name)
			Expect(*security.ReadOnlyRootFilesystem).To(BeTrue(),
				"container %q may write to its root filesystem", container.Name)
		}
	})

	It("mounts a size-capped emptyDir at /tmp in every replica container", func() {
		pod := agentPod()
		volumes := map[string]corev1.Volume{}
		for _, volume := range pod.Volumes {
			volumes[volume.Name] = volume
		}
		for _, container := range pod.Containers {
			var tmp *corev1.VolumeMount
			for i := range container.VolumeMounts {
				if container.VolumeMounts[i].MountPath == "/tmp" {
					tmp = &container.VolumeMounts[i]
				}
			}
			Expect(tmp).NotTo(BeNil(), "container %q mounts nothing at /tmp", container.Name)
			Expect(tmp.ReadOnly).To(BeFalse(), "container %q mounts /tmp read-only", container.Name)
			Expect(tmp.SubPath).To(BeEmpty())

			volume, ok := volumes[tmp.Name]
			Expect(ok).To(BeTrue(), "the pod has no volume %q for /tmp", tmp.Name)
			Expect(volume.EmptyDir).NotTo(BeNil(), "/tmp of container %q is not an emptyDir", container.Name)
			Expect(volume.EmptyDir.SizeLimit).NotTo(BeNil(), "/tmp's emptyDir has no sizeLimit")
			Expect(volume.EmptyDir.SizeLimit.Sign()).To(Equal(1), "/tmp's emptyDir sizeLimit is not positive")
		}
	})
})
