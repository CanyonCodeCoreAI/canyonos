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
	autoscalingv2 "k8s.io/api/autoscaling/v2"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/redisstate"
)

// testContainer names the container of pods the tests create by hand.
const testContainer = "agent"

// redisBeingDeleted puts the project's own Redis StatefulSet in namespace in the state
// a namespace's deletion leaves it in: being deleted. A finalizer of the test's keeps
// it there, as envtest has no garbage collector to finish it.
func redisBeingDeleted(namespace string) {
	redis := &appsv1.StatefulSet{}
	Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: builders.RedisName(testProjectName)}, redis)).To(Succeed())
	redis.Finalizers = append(redis.Finalizers, "test.canyonos.canyoncode.ai/hold")
	Expect(k8sClient.Update(ctx, redis)).To(Succeed())
	Expect(k8sClient.Delete(ctx, redis)).To(Succeed())
}

var _ = Describe("CanyonAgent controller", func() {
	ctx := context.Background()
	var namespace string
	var counter int
	// rdb stands in for the project's Redis.
	var rdb *redis.Client
	reconciler := &CanyonAgentReconciler{}

	reconcileAgent := func(name string) *canyonosv1alpha1.CanyonAgent {
		_, err := reconciler.Reconcile(ctx, reconcile.Request{
			NamespacedName: client.ObjectKey{Namespace: namespace, Name: name},
		})
		Expect(err).NotTo(HaveOccurred())
		agent := &canyonosv1alpha1.CanyonAgent{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, agent)).To(Succeed())
		return agent
	}
	readyReason := func(agent *canyonosv1alpha1.CanyonAgent) string {
		return meta.FindStatusCondition(agent.Status.Conditions, ConditionReady).Reason
	}
	createAgent := func(mutate func(*canyonosv1alpha1.CanyonAgent)) {
		agent := validAgent(testAgentName)
		agent.Namespace = namespace
		if mutate != nil {
			mutate(agent)
		}
		Expect(k8sClient.Create(ctx, agent)).To(Succeed())
	}
	createProject := func(redisReady bool) {
		project := validProject(testProjectName)
		project.Namespace = namespace
		Expect(k8sClient.Create(ctx, project)).To(Succeed())
		if redisReady {
			setCondition(&project.Status.Conditions, project.Generation, ConditionRedisReady, true, "", "")
			Expect(k8sClient.Status().Update(ctx, project)).To(Succeed())
			// A ready Redis has its StatefulSet, as the project controller makes it.
			Expect(k8sClient.Create(ctx, builders.RedisStatefulSet(project, "redis:test", "1"))).To(Succeed())
		}
	}

	BeforeEach(func() {
		reconciler.Client = k8sClient
		reconciler.Scheme = k8sClient.Scheme()
		reconciler.APIReader = k8sClient
		rdb = redis.NewClient(&redis.Options{Addr: miniredis.RunT(GinkgoT()).Addr()})
		reconciler.RedisFor = func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
			return rdb, nil
		}
		reconciler.RedisLogin = nil
		counter++
		namespace = fmt.Sprintf("agent-%d", counter)
		Expect(k8sClient.Create(ctx, &corev1.Namespace{
			ObjectMeta: metav1.ObjectMeta{Name: namespace},
		})).To(Succeed())
	})

	It("waits for its project's Redis", func() {
		createProject(false)
		createAgent(nil)
		Expect(readyReason(reconcileAgent(testAgentName))).To(Equal("WaitingForProject"))
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName},
			&appsv1.StatefulSet{})).NotTo(Succeed())
	})

	It("says when its project does not exist", func() {
		createAgent(nil)
		Expect(readyReason(reconcileAgent(testAgentName))).To(Equal("ProjectNotFound"))
	})

	It("refuses a name routing would not find", func() {
		createProject(true)
		agent := validAgent("hello")
		agent.Namespace = namespace
		Expect(k8sClient.Create(ctx, agent)).To(Succeed())
		reconciled := reconcileAgent("hello")
		condition := meta.FindStatusCondition(reconciled.Status.Conditions, ConditionReady)
		Expect(condition.Reason).To(Equal("NameMismatch"))
		Expect(condition.Message).To(ContainSubstring(`"` + testAgentName + `"`))
	})

	It("runs a database on its own disk and routes other agents to it", func() {
		const dbName = "acme-statedb"
		createProject(true)
		db := validAgent(dbName)
		db.Namespace = namespace
		db.Spec.AgentName, db.Spec.Image, db.Spec.Type = testDatabaseAgent, testDatabaseImage, builders.TypeDatabase
		db.Spec.Replicas = new(int32(3))
		db.Spec.Database = &canyonosv1alpha1.DatabaseSpec{
			Port: 5432, MountPath: testDatabaseMount, RunAsUser: new(int64(70)), FSGroup: new(int64(70)),
		}
		Expect(k8sClient.Create(ctx, db)).To(Succeed())
		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name: dbName + "-0", Namespace: namespace,
				Labels: map[string]string{builders.LabelAgent: dbName, builders.LabelProject: testProjectName},
			},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testDatabaseImage}}},
		}
		Expect(k8sClient.Create(ctx, pod)).To(Succeed())
		setPodReady(pod, true)

		reconcileAgent(dbName)

		statefulSet := &appsv1.StatefulSet{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: dbName}, statefulSet)).To(Succeed())
		Expect(*statefulSet.Spec.Replicas).To(Equal(int32(1)), "one copy of its data")
		Expect(statefulSet.Spec.VolumeClaimTemplates).To(HaveLen(1))
		Expect(statefulSet.Spec.UpdateStrategy.Type).To(Equal(appsv1.RollingUpdateStatefulSetStrategyType))
		expectEnvKeepsContract("database", statefulSet.Spec.Template.Spec.Containers[0].Env, db.Spec.Env)
		expectRecordKeepsContract(rdb.HGetAll(ctx, redisstate.ReplicaKey("StateDB", string(pod.UID))).Val())
		service := &corev1.Service{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: dbName}, service)).To(Succeed())
		Expect(service.Spec.Ports[0].Port).To(Equal(int32(5432)))
		address := dbName + "-0." + dbName + "." + namespace + ".svc:5432"
		Expect(rdb.HGet(ctx, redisstate.AddressesKey, testDatabaseAgent).Val()).To(Equal(redisstate.AddressesJSON([]string{address})))
	})

	It("runs a StatefulSet behind a headless Service once Redis is ready", func() {
		createProject(true)
		createAgent(func(a *canyonosv1alpha1.CanyonAgent) { a.Spec.Replicas = new(int32(2)) })
		agent := reconcileAgent(testAgentName)

		for _, obj := range []client.Object{&appsv1.StatefulSet{}, &corev1.Service{}} {
			Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, obj)).To(Succeed())
			Expect(obj.GetOwnerReferences()).To(HaveLen(1))
			Expect(obj.GetOwnerReferences()[0].Kind).To(Equal("CanyonAgent"))
		}
		Expect(agent.Status.Selector).To(Equal(
			builders.LabelAgent + "=" + testAgentName + "," + builders.LabelProject + "=" + testProjectName))
		Expect(readyReason(agent)).To(Equal("Starting"))

		statefulSet := &appsv1.StatefulSet{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, statefulSet)).To(Succeed())
		Expect(*statefulSet.Spec.Replicas).To(Equal(int32(2)))
		expectEnvKeepsContract("agent", statefulSet.Spec.Template.Spec.Containers[0].Env, nil)
		statefulSet.Status.Replicas = 2
		statefulSet.Status.ReadyReplicas = 2
		statefulSet.Status.AvailableReplicas = 2
		Expect(k8sClient.Status().Update(ctx, statefulSet)).To(Succeed())

		agent = reconcileAgent(testAgentName)
		Expect(meta.IsStatusConditionTrue(agent.Status.Conditions, ConditionReady)).To(BeTrue())
		Expect(agent.Status.ReadyReplicas).To(Equal(int32(2)))
	})

	It("restarts its pods with a rotated Redis password", func() {
		login := "first"
		reconciler.RedisLogin = func(context.Context, *canyonosv1alpha1.CanyonProject) (string, error) {
			return login, nil
		}
		createProject(true)
		createAgent(nil)
		reconcileAgent(testAgentName)
		template := func() map[string]string {
			statefulSet := &appsv1.StatefulSet{}
			Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, statefulSet)).
				To(Succeed())
			return statefulSet.Spec.Template.Annotations
		}
		Expect(template()).To(HaveKeyWithValue(builders.RedisLoginAnnotation, "first"))

		login = "rotated"
		reconcileAgent(testAgentName)
		Expect(template()).To(HaveKeyWithValue(builders.RedisLoginAnnotation, "rotated"))
	})

	It("reports a new image as rolling out until its StatefulSet takes it", func() {
		createProject(true)
		createAgent(nil)
		reconcileAgent(testAgentName)
		// The StatefulSet controller has taken the first spec, and its pod is ready.
		statefulSet := &appsv1.StatefulSet{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, statefulSet)).To(Succeed())
		statefulSet.Status.ObservedGeneration = statefulSet.Generation
		statefulSet.Status.Replicas = 1
		statefulSet.Status.ReadyReplicas = 1
		Expect(k8sClient.Status().Update(ctx, statefulSet)).To(Succeed())
		agent := reconcileAgent(testAgentName)
		Expect(meta.IsStatusConditionTrue(agent.Status.Conditions, ConditionUpdated)).To(BeTrue())

		agent.Spec.Image = "localhost:5001/canyonos-helloworld-helloagent:new-code"
		Expect(k8sClient.Update(ctx, agent)).To(Succeed())
		agent = reconcileAgent(testAgentName)
		updated := meta.FindStatusCondition(agent.Status.Conditions, ConditionUpdated)
		Expect(updated.Status).To(Equal(metav1.ConditionFalse))
		Expect(updated.Reason).To(Equal("RollingOut"))
		Expect(updated.ObservedGeneration).To(Equal(agent.Generation))
	})

	It("replaces old pods that do not serve without waiting for the new spec's, one at a time", func() {
		// An operator upgrade gave the pods a spec their image could not run (a project
		// deployed before internal TLS): they crash-loop, the surge replica too. A later
		// spec must still reach every one of them, with no pod deleted by hand.
		createProject(true)
		createAgent(nil)
		reconcileAgent(testAgentName)
		statefulSet := &appsv1.StatefulSet{}
		takeSpec := func(revision string) {
			Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, statefulSet)).
				To(Succeed())
			statefulSet.Status.ObservedGeneration = statefulSet.Generation
			statefulSet.Status.Replicas = 2
			statefulSet.Status.UpdateRevision = revision
			Expect(k8sClient.Status().Update(ctx, statefulSet)).To(Succeed())
		}
		crashLooping := func(index int) *corev1.Pod {
			pod := &corev1.Pod{
				ObjectMeta: metav1.ObjectMeta{
					Name: fmt.Sprintf("%s-%d", testAgentName, index), Namespace: namespace,
					Labels: map[string]string{
						builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName,
						appsv1.ControllerRevisionHashLabelKey: "unreadable-certificate",
					},
				},
				Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testAgentImage}}},
			}
			Expect(k8sClient.Create(ctx, pod)).To(Succeed())
			setPodReady(pod, false)
			return pod
		}
		gone := func(pod *corev1.Pod) bool {
			return apierrors.IsNotFound(k8sClient.Get(ctx, client.ObjectKeyFromObject(pod), &corev1.Pod{}))
		}
		first, surge := crashLooping(0), crashLooping(1)

		takeSpec("fixed")
		reconcileAgent(testAgentName)
		Expect(gone(surge)).To(BeTrue(), "the highest crash-looping pod is replaced first")
		Expect(gone(first)).To(BeFalse(), "one at a time")

		takeSpec("fixed")
		agent := reconcileAgent(testAgentName)
		Expect(gone(first)).To(BeTrue(), "then the next, with no pod of the new spec serving yet")
		Expect(meta.FindStatusCondition(agent.Status.Conditions, ConditionUpdated).Reason).To(Equal("RollingOut"))
	})

	It("follows a new replica count, as /scale sets it", func() {
		createProject(true)
		createAgent(nil)
		reconcileAgent(testAgentName)

		agent := &canyonosv1alpha1.CanyonAgent{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, agent)).To(Succeed())
		agent.Spec.Replicas = new(int32(3))
		Expect(k8sClient.Update(ctx, agent)).To(Succeed())
		reconcileAgent(testAgentName)

		statefulSet := &appsv1.StatefulSet{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, statefulSet)).To(Succeed())
		Expect(*statefulSet.Spec.Replicas).To(Equal(int32(3)))
	})

	It("writes its ready replicas and the routing table into the project's Redis", func() {
		createProject(true)
		createAgent(func(a *canyonosv1alpha1.CanyonAgent) {
			a.Spec.Replicas = new(int32(2))
			a.Spec.Stateful = true
		})
		createPod := func(index int, ready bool) *corev1.Pod {
			pod := &corev1.Pod{
				ObjectMeta: metav1.ObjectMeta{
					Name: fmt.Sprintf("%s-%d", testAgentName, index), Namespace: namespace,
					Labels: map[string]string{builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName},
				},
				Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testAgentImage}}},
			}
			Expect(k8sClient.Create(ctx, pod)).To(Succeed())
			setPodReady(pod, ready)
			return pod
		}
		endpoint := func(index int) string {
			return fmt.Sprintf("%s-%d.%s.%s.svc:%d", testAgentName, index, testAgentName, namespace, redisstate.ReplicaPort)
		}
		const agentName = "HelloAgent"

		first := createPod(0, true)
		second := createPod(1, false)
		reconcileAgent(testAgentName)
		Expect(rdb.SMembers(ctx, redisstate.ReplicaSetKey(agentName)).Val()).To(ConsistOf(redisstate.ReplicaID(agentName, string(first.UID))))
		record := rdb.HGetAll(ctx, redisstate.ReplicaKey(agentName, string(first.UID))).Val()
		Expect(record).To(HaveKeyWithValue("address", endpoint(0)))
		Expect(record).To(HaveKeyWithValue("replica_uid", string(first.UID)))
		Expect(record["replica_id"]).To(MatchRegexp(`^HelloAgent-[0-9a-f]{8}$`))
		expectRecordKeepsContract(record)
		Expect(rdb.Get(ctx, redisstate.DesiredReplicasKey(agentName)).Val()).To(Equal("2"))
		Expect(rdb.HGet(ctx, redisstate.StatefulKey, agentName).Val()).To(Equal("true"))

		By("a replica turning ready joins routing")
		setPodReady(second, true)
		reconcileAgent(testAgentName)
		// Both pods share a creation second, so their order follows their random replica IDs.
		Expect(rdb.HGet(ctx, redisstate.AddressesKey, agentName).Val()).To(Or(
			Equal(redisstate.AddressesJSON([]string{endpoint(0), endpoint(1)})),
			Equal(redisstate.AddressesJSON([]string{endpoint(1), endpoint(0)}))))

		By("a terminating replica leaves routing before it stops")
		first.Finalizers = []string{"test.canyoncode.ai/hold"}
		Expect(k8sClient.Update(ctx, first)).To(Succeed())
		Expect(k8sClient.Delete(ctx, first)).To(Succeed())
		reconcileAgent(testAgentName)
		Expect(rdb.HGet(ctx, redisstate.AddressesKey, agentName).Val()).To(Equal(
			redisstate.AddressesJSON([]string{endpoint(1)})))
		Expect(rdb.Exists(ctx, redisstate.ReplicaKey(agentName, string(first.UID))).Val()).To(BeZero())

		Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(first), first)).To(Succeed())
		first.Finalizers = nil
		Expect(k8sClient.Update(ctx, first)).To(Succeed())
	})

	It("keeps running an agent named as before projects shared a namespace, until one of the new name does", func() {
		const legacy = "helloagent"
		createProject(true)
		old := validAgent(legacy)
		old.Namespace = namespace
		Expect(k8sClient.Create(ctx, old)).To(Succeed())
		oldPod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: legacy + "-0", Namespace: namespace,
				Labels: map[string]string{builders.LabelAgent: legacy, builders.LabelProject: testProjectName}},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testAgentImage}}},
		}
		Expect(k8sClient.Create(ctx, oldPod)).To(Succeed())
		setPodReady(oldPod, true)
		Expect(readyReason(reconcileAgent(legacy))).To(Equal("Starting"))
		get := func(obj client.Object, name string) error {
			return k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, obj)
		}
		Expect(get(&appsv1.StatefulSet{}, legacy)).To(Succeed())
		oldAddress := fmt.Sprintf("%s-0.%s.%s.svc:50051", legacy, legacy, namespace)
		Expect(rdb.HGet(ctx, redisstate.AddressesKey, "HelloAgent").Val()).To(Equal(
			redisstate.AddressesJSON([]string{oldAddress})))

		By("a CanyonAgent of the new name takes over the agent")
		createAgent(nil)
		Expect(reconciler.siblingsOfAgent(ctx, &canyonosv1alpha1.CanyonAgent{
			ObjectMeta: metav1.ObjectMeta{Name: testAgentName, Namespace: namespace},
			Spec:       canyonosv1alpha1.CanyonAgentSpec{ProjectRef: testProjectName, AgentName: "HelloAgent"},
		})).To(ConsistOf(reconcile.Request{NamespacedName: client.ObjectKey{Namespace: namespace, Name: legacy}}))
		newPod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: testAgentName + "-0", Namespace: namespace,
				Labels: map[string]string{builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName}},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testAgentImage}}},
		}
		Expect(k8sClient.Create(ctx, newPod)).To(Succeed())
		setPodReady(newPod, true)
		reconcileAgent(testAgentName)
		superseded := reconcileAgent(legacy)
		Expect(readyReason(superseded)).To(Equal("Superseded"))
		newAddress := fmt.Sprintf("%s-0.%s.%s.svc:50051", testAgentName, testAgentName, namespace)
		Expect(rdb.HGet(ctx, redisstate.AddressesKey, "HelloAgent").Val()).To(Equal(
			redisstate.AddressesJSON([]string{newAddress})))

		By("deleting the old one stops its pods and leaves the agent's records to the new one")
		Expect(k8sClient.Delete(ctx, superseded)).To(Succeed())
		Expect(k8sClient.Delete(ctx, oldPod)).To(Succeed())
		_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(superseded)})
		Expect(err).NotTo(HaveOccurred())
		Expect(apierrors.IsNotFound(get(&appsv1.StatefulSet{}, legacy))).To(BeTrue())
		Expect(apierrors.IsNotFound(get(&canyonosv1alpha1.CanyonAgent{}, legacy))).To(BeTrue())
		Expect(rdb.HGet(ctx, redisstate.AddressesKey, "HelloAgent").Val()).To(Equal(
			redisstate.AddressesJSON([]string{newAddress})))
		Expect(rdb.SMembers(ctx, redisstate.ReplicaSetKey("HelloAgent")).Val()).NotTo(BeEmpty())
	})

	It("moves a database to its new name on the disk it had, once its old pod has stopped", func() {
		const legacy, dbName = "statedb", "acme-statedb"
		createProject(true)
		oldLabels := map[string]string{builders.LabelAgent: legacy, builders.LabelProject: testProjectName}
		disk := &corev1.PersistentVolumeClaim{
			ObjectMeta: metav1.ObjectMeta{Name: "data-statedb-0", Namespace: namespace, Labels: oldLabels},
			Spec: corev1.PersistentVolumeClaimSpec{
				AccessModes: []corev1.PersistentVolumeAccessMode{corev1.ReadWriteOnce},
				Resources: corev1.VolumeResourceRequirements{
					Requests: corev1.ResourceList{corev1.ResourceStorage: resource.MustParse("1Gi")}},
			},
		}
		Expect(k8sClient.Create(ctx, disk)).To(Succeed())
		oldPod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: legacy + "-0", Namespace: namespace, Labels: oldLabels},
			Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testDatabaseImage}}},
		}
		Expect(k8sClient.Create(ctx, oldPod)).To(Succeed())
		db := validAgent(dbName)
		db.Namespace = namespace
		db.Spec.AgentName, db.Spec.Image, db.Spec.Type = testDatabaseAgent, testDatabaseImage, builders.TypeDatabase
		db.Spec.Database = &canyonosv1alpha1.DatabaseSpec{Port: 5432, MountPath: testDatabaseMount}
		Expect(k8sClient.Create(ctx, db)).To(Succeed())

		Expect(readyReason(reconcileAgent(dbName))).To(Equal("WaitingForOldDatabase"))
		err := k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: dbName}, &appsv1.StatefulSet{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue(), "never two database servers on one disk")

		Expect(k8sClient.Delete(ctx, oldPod)).To(Succeed())
		reconcileAgent(dbName)
		statefulSet := &appsv1.StatefulSet{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: dbName}, statefulSet)).To(Succeed())
		Expect(statefulSet.Spec.VolumeClaimTemplates).To(BeEmpty())
		Expect(builders.ClaimInUse(statefulSet)).To(Equal("data-statedb-0"))
		Expect(statefulSet.Spec.Template.Spec.Containers[0].VolumeMounts).To(ContainElement(
			corev1.VolumeMount{Name: builders.DatabaseVolume, MountPath: testDatabaseMount}))

		By("and keeps it on every later pass")
		reconcileAgent(dbName)
		Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(statefulSet), statefulSet)).To(Succeed())
		Expect(builders.ClaimInUse(statefulSet)).To(Equal("data-statedb-0"))
	})

	It("names a new database's disk after its StatefulSet, as before", func() {
		createProject(true)
		db := validAgent("acme-freshdb")
		db.Namespace = namespace
		db.Spec.AgentName, db.Spec.Image, db.Spec.Type = "FreshDB", testDatabaseImage, "database"
		db.Spec.Database = &canyonosv1alpha1.DatabaseSpec{Port: 5432, MountPath: testDatabaseMount}
		Expect(k8sClient.Create(ctx, db)).To(Succeed())
		reconcileAgent(db.Name)
		statefulSet := &appsv1.StatefulSet{}
		Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(db), statefulSet)).To(Succeed())
		Expect(statefulSet.Spec.VolumeClaimTemplates).To(HaveLen(1))
		Expect(builders.ClaimInUse(statefulSet)).To(BeEmpty())
	})

	It("wakes an agent when one of its pods changes", func() {
		pod := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{
			Name: testAgentName + "-0", Namespace: namespace, Labels: map[string]string{builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName},
		}}
		Expect(reconciler.agentOfPod(ctx, pod)).To(ConsistOf(
			reconcile.Request{NamespacedName: client.ObjectKey{Namespace: namespace, Name: testAgentName}},
		))
		Expect(reconciler.agentOfPod(ctx, &corev1.Pod{})).To(BeEmpty())
	})

	It("holds a deleted agent until it is out of routing and Redis", func() {
		createProject(true)
		createAgent(nil)
		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{
				Name: testAgentName + "-0", Namespace: namespace,
				Labels: map[string]string{builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName},
			},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testAgentImage}}},
		}
		Expect(k8sClient.Create(ctx, pod)).To(Succeed())
		setPodReady(pod, true)
		agent := reconcileAgent(testAgentName)
		Expect(agent.Finalizers).To(ContainElement(Finalizer))
		Expect(rdb.HExists(ctx, redisstate.AddressesKey, "HelloAgent").Val()).To(BeTrue())

		status := redisstate.StatusKey(fmt.Sprintf("%s-0.%s.%s.svc:50051", testAgentName, testAgentName, namespace))
		rdb.Set(ctx, status, "draining", 0)

		Expect(k8sClient.Delete(ctx, agent)).To(Succeed())
		result, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).NotTo(HaveOccurred())
		By("first out of routing, its records and count gone")
		Expect(rdb.SIsMember(ctx, redisstate.AgentsKey, "HelloAgent").Val()).To(BeFalse())
		Expect(rdb.HExists(ctx, redisstate.AddressesKey, "HelloAgent").Val()).To(BeFalse())
		Expect(rdb.Exists(ctx, redisstate.ReplicaKey("HelloAgent", string(pod.UID)), redisstate.ReplicaSetKey("HelloAgent"),
			redisstate.DesiredReplicasKey("HelloAgent")).Val()).To(BeZero())
		Expect(rdb.SIsMember(ctx, redisstate.AgentsKey, "endpoint").Val()).To(BeTrue())
		By("then its StatefulSet deleted, and the agent held while its pod drains")
		err = k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testAgentName}, &appsv1.StatefulSet{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
		Expect(result.RequeueAfter).To(BeNumerically(">", 0))
		Expect(rdb.Get(ctx, status).Val()).To(Equal("draining"))
		Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(agent), &canyonosv1alpha1.CanyonAgent{})).To(Succeed())

		By("once its pod is gone, its keys go and the agent is released")
		Expect(k8sClient.Delete(ctx, pod)).To(Succeed())
		_, err = reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).NotTo(HaveOccurred())
		Expect(rdb.Exists(ctx, status).Val()).To(BeZero())
		err = k8sClient.Get(ctx, client.ObjectKeyFromObject(agent), &canyonosv1alpha1.CanyonAgent{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
	})

	// A namespace's deletion takes the Redis password Secret away too: every login fails.
	loginFails := RedisFor(func(context.Context, *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
		return nil, fmt.Errorf("the Redis password Secret %s/canyonos-redis does not exist", namespace)
	})

	It("releases a deleted agent at once when the project's own Redis is being deleted", func() {
		createProject(true)
		createAgent(nil)
		agent := reconcileAgent(testAgentName)
		reconciler.RedisFor = loginFails
		redisBeingDeleted(namespace)

		Expect(k8sClient.Delete(ctx, agent)).To(Succeed())
		_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).NotTo(HaveOccurred())
		err = k8sClient.Get(ctx, client.ObjectKeyFromObject(agent), &canyonosv1alpha1.CanyonAgent{})
		Expect(apierrors.IsNotFound(err)).To(BeTrue())
	})

	It("still cleans an external Redis, which outlives the project", func() {
		project := validProject(testProjectName)
		project.Namespace = namespace
		project.Spec.Redis.Mode = redisExternal
		project.Spec.Redis.Host = "redis.example.internal"
		Expect(k8sClient.Create(ctx, project)).To(Succeed())
		setCondition(&project.Status.Conditions, project.Generation, ConditionRedisReady, true, "", "")
		Expect(k8sClient.Status().Update(ctx, project)).To(Succeed())
		createAgent(nil)
		agent := reconcileAgent(testAgentName)
		reconciler.RedisFor = loginFails

		Expect(k8sClient.Delete(ctx, agent)).To(Succeed())
		_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(agent)})
		Expect(err).To(MatchError(ContainSubstring("does not exist")))
		Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(agent), &canyonosv1alpha1.CanyonAgent{})).To(Succeed())
	})

	It("deleting a wrongly named CanyonAgent leaves the real one alone", func() {
		createProject(true)
		createAgent(nil)
		reconcileAgent(testAgentName)
		Expect(rdb.Exists(ctx, redisstate.DesiredReplicasKey("HelloAgent")).Val()).To(Equal(int64(1)))

		wrong := validAgent("hello")
		wrong.Namespace = namespace
		Expect(k8sClient.Create(ctx, wrong)).To(Succeed())
		reconcileAgent("hello")
		Expect(k8sClient.Delete(ctx, wrong)).To(Succeed())
		_, err := reconciler.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(wrong)})
		Expect(err).NotTo(HaveOccurred())

		Expect(rdb.Exists(ctx, redisstate.DesiredReplicasKey("HelloAgent")).Val()).To(Equal(int64(1)))
		Expect(rdb.SIsMember(ctx, redisstate.AgentsKey, "HelloAgent").Val()).To(BeTrue())
	})

	It("reports an HPA that also scales it, and changes nothing", func() {
		createProject(true)
		createAgent(nil)
		agent := reconcileAgent(testAgentName)
		Expect(meta.IsStatusConditionFalse(agent.Status.Conditions, ConditionScalingConflict)).To(BeTrue())

		hpa := &autoscalingv2.HorizontalPodAutoscaler{
			ObjectMeta: metav1.ObjectMeta{Name: "keda-hpa-helloagent", Namespace: namespace},
			Spec: autoscalingv2.HorizontalPodAutoscalerSpec{
				ScaleTargetRef: autoscalingv2.CrossVersionObjectReference{
					APIVersion: "canyonos.canyoncode.ai/v1alpha1", Kind: "CanyonAgent", Name: testAgentName,
				},
				MaxReplicas: 5,
			},
		}
		Expect(k8sClient.Create(ctx, hpa)).To(Succeed())
		Expect(reconciler.agentOfHPA(ctx, hpa)).To(ConsistOf(
			reconcile.Request{NamespacedName: client.ObjectKey{Namespace: namespace, Name: testAgentName}},
		))

		agent = reconcileAgent(testAgentName)
		condition := meta.FindStatusCondition(agent.Status.Conditions, ConditionScalingConflict)
		Expect(condition.Status).To(Equal(metav1.ConditionTrue))
		Expect(condition.Message).To(ContainSubstring("keda-hpa-helloagent"))
		Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(hpa), hpa)).To(Succeed())

		Expect(scaledAgent(autoscalingv2.CrossVersionObjectReference{
			APIVersion: "apps/v1", Kind: "StatefulSet", Name: testAgentName,
		})).To(Equal(testAgentName))
		Expect(scaledAgent(autoscalingv2.CrossVersionObjectReference{
			APIVersion: "apps/v1", Kind: "Deployment", Name: testAgentName,
		})).To(BeEmpty())
	})

	It("wakes a project's agents when the project changes", func() {
		createProject(true)
		createAgent(nil)
		other := validAgent("other")
		other.Namespace = namespace
		other.Spec.ProjectRef = "elsewhere"
		Expect(k8sClient.Create(ctx, other)).To(Succeed())

		project := &canyonosv1alpha1.CanyonProject{}
		Expect(k8sClient.Get(ctx, client.ObjectKey{Namespace: namespace, Name: testProjectName}, project)).To(Succeed())
		Expect(reconciler.agentsOfProject(ctx, project)).To(ConsistOf(
			reconcile.Request{NamespacedName: client.ObjectKey{Namespace: namespace, Name: testAgentName}},
		))
	})
})

// setPodReady sets a pod's Ready condition, as the kubelet would from its probe.
func setPodReady(pod *corev1.Pod, ready bool) {
	status := corev1.ConditionFalse
	if ready {
		status = corev1.ConditionTrue
	}
	pod.Status.Conditions = []corev1.PodCondition{{Type: corev1.PodReady, Status: status}}
	ExpectWithOffset(1, k8sClient.Status().Update(context.Background(), pod)).To(Succeed())
}

var _ = Describe("Scheduling problems", func() {
	It("names the scheduler's reason a pod has no node", func() {
		namespace := "unschedulable"
		Expect(k8sClient.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})).To(Succeed())
		pod := &corev1.Pod{
			ObjectMeta: metav1.ObjectMeta{Name: testAgentName + "-0", Namespace: namespace,
				Labels: map[string]string{builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName}},
			Spec: corev1.PodSpec{Containers: []corev1.Container{{Name: testContainer, Image: testAgentImage}}},
		}
		Expect(k8sClient.Create(ctx, pod)).To(Succeed())
		selector := map[string]string{builders.LabelAgent: testAgentName, builders.LabelProject: testProjectName}
		Expect(unschedulable(ctx, k8sClient, namespace, selector)).To(BeEmpty())

		pod.Status.Conditions = []corev1.PodCondition{{
			Type: corev1.PodScheduled, Status: corev1.ConditionFalse, Reason: corev1.PodReasonUnschedulable,
			Message: "0/2 nodes are available: 2 Insufficient cpu.",
		}}
		Expect(k8sClient.Status().Update(ctx, pod)).To(Succeed())
		Expect(unschedulable(ctx, k8sClient, namespace, selector)).To(
			Equal(testAgentName + "-0 has no node to run on: 0/2 nodes are available: 2 Insufficient cpu."))
	})
})
