/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
)

// The names every project's objects had when a namespace ran one project. A project
// made then gets objects of its own names (builders.ObjectName), which never equal
// these, and its old ones are deleted.
const (
	legacyEndpoint = "canyonos-endpoint"
	legacyWorkload = "endpoint"
	legacyRedis    = "canyonos-redis"
	legacyGC       = "canyonos-gc"
	legacyAPIKey   = "canyonos-api-key"
	// legacyRedisVolume is the volume claim template of its Redis.
	legacyRedisVolume = "data"
)

// Delete: a project's objects of the old names go once it has its own.
// +kubebuilder:rbac:groups="",resources=services;serviceaccounts;secrets,verbs=delete
// +kubebuilder:rbac:groups=apps,resources=deployments,verbs=delete
// +kubebuilder:rbac:groups=networking.k8s.io,resources=networkpolicies,verbs=delete
// +kubebuilder:rbac:groups=rbac.authorization.k8s.io,resources=roles;rolebindings,verbs=delete
// Its Redis's and its databases' disks carry over to their StatefulSets of the new names;
// Redis's is then owned by the project, which it goes with.
// +kubebuilder:rbac:groups="",resources=persistentvolumeclaims,verbs=get;list;watch;update;patch

type legacyObject struct {
	obj  client.Object
	name string
}

// removeLegacyObjects deletes the project's objects of the old names, those the
// project controls and no one else's. Its Redis's StatefulSet goes without its disk,
// which its Redis of the new name mounts (legacyRedisClaim). A namespace's other
// projects' objects are never touched: they are not controlled by this one.
func (r *CanyonProjectReconciler) removeLegacyObjects(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) error {
	cached := []legacyObject{
		{&appsv1.StatefulSet{}, legacyWorkload},
		{&corev1.Service{}, legacyWorkload},
		{&corev1.Service{}, legacyEndpoint},
		{&networkingv1.Ingress{}, legacyEndpoint},
		{&appsv1.Deployment{}, legacyGC},
		{&corev1.ServiceAccount{}, legacyGC},
		{&rbacv1.Role{}, legacyGC},
		{&rbacv1.RoleBinding{}, legacyGC},
		{&corev1.Service{}, legacyRedis},
		{&networkingv1.NetworkPolicy{}, legacyRedis},
	}
	var found []client.Object
	for _, legacy := range cached {
		obj, err := r.controlledObject(ctx, r.Client, project, legacy)
		if err != nil {
			return err
		}
		if obj != nil {
			found = append(found, obj)
		}
	}
	redis, err := r.controlledObject(ctx, r.Client, project, legacyObject{&appsv1.StatefulSet{}, legacyRedis})
	if err != nil {
		return err
	}
	if len(found) == 0 && redis == nil {
		// Nothing of the old names left, or never any: Secrets are not cached, and are
		// only read while there is something else to remove (they are removed first).
		return nil
	}
	logf.FromContext(ctx).Info("moving the project's objects to names of its own")

	for _, name := range []string{legacyRedis, legacyAPIKey} {
		secret, err := r.controlledObject(ctx, r.APIReader, project, legacyObject{&corev1.Secret{}, name})
		if err != nil {
			return err
		}
		if secret != nil {
			found = append(found, secret)
		}
	}
	if redis != nil {
		// Orphaned, not deleted with its dependents: its disk stays, for its Redis of the
		// new name. Its pod is deleted here, as the StatefulSet would have.
		if err := client.IgnoreNotFound(r.Delete(ctx, redis, client.PropagationPolicy(metav1.DeletePropagationOrphan))); err != nil {
			return err
		}
		if err := r.deleteLegacyRedisPod(ctx, project); err != nil {
			return err
		}
	}
	for _, obj := range found {
		if err := client.IgnoreNotFound(r.Delete(ctx, obj)); err != nil {
			return err
		}
	}
	return nil
}

// controlledObject reads the object of legacy's kind and name in the project's
// namespace with reader; nil when there is none, it is being deleted, or the project
// does not control it.
func (r *CanyonProjectReconciler) controlledObject(
	ctx context.Context, reader client.Reader, project *canyonosv1alpha1.CanyonProject, legacy legacyObject,
) (client.Object, error) {
	obj := legacy.obj
	err := reader.Get(ctx, client.ObjectKey{Namespace: project.Namespace, Name: legacy.name}, obj)
	if apierrors.IsNotFound(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if !metav1.IsControlledBy(obj, project) || obj.GetDeletionTimestamp() != nil {
		return nil, nil
	}
	return obj, nil
}

// legacyRedisPod is the project's Redis pod of the old name, or nil.
func (r *CanyonProjectReconciler) legacyRedisPod(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) (*corev1.Pod, error) {
	pod := &corev1.Pod{}
	err := r.Get(ctx, client.ObjectKey{Namespace: project.Namespace, Name: legacyRedis + "-0"}, pod)
	if apierrors.IsNotFound(err) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if pod.Labels[builders.LabelProject] != project.Name || pod.Labels[builders.LabelName] != builders.RedisComponent {
		return nil, nil
	}
	return pod, nil
}

func (r *CanyonProjectReconciler) deleteLegacyRedisPod(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) error {
	pod, err := r.legacyRedisPod(ctx, project)
	if err != nil || pod == nil || pod.DeletionTimestamp != nil {
		return err
	}
	return client.IgnoreNotFound(r.Delete(ctx, pod))
}

// legacyRedisClaim is the disk of the project's Redis of the old name, for its Redis
// StatefulSet of the new name to mount: "" for a project that never had one, or whose
// Redis StatefulSet already has its own. waiting while the old Redis's pod still runs:
// two Redis servers must never write one disk. The disk is made the project's, so it
// goes with the project as the old one would have.
func (r *CanyonProjectReconciler) legacyRedisClaim(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) (claim string, waiting bool, err error) {
	statefulSet := &appsv1.StatefulSet{}
	err = r.Get(ctx, client.ObjectKey{Namespace: project.Namespace, Name: builders.RedisName(project.Name)}, statefulSet)
	if err == nil {
		return builders.ClaimInUse(statefulSet), false, nil
	}
	if !apierrors.IsNotFound(err) {
		return "", false, err
	}
	pod, err := r.legacyRedisPod(ctx, project)
	if err != nil || pod != nil {
		return "", pod != nil, err
	}
	pvc := &corev1.PersistentVolumeClaim{}
	name := builders.LegacyClaim(legacyRedisVolume, legacyRedis)
	err = r.Get(ctx, client.ObjectKey{Namespace: project.Namespace, Name: name}, pvc)
	if apierrors.IsNotFound(err) {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	if pvc.Labels[builders.LabelProject] != project.Name || pvc.DeletionTimestamp != nil {
		return "", false, nil
	}
	if !ownedBy(pvc, project) {
		if err := controllerutil.SetOwnerReference(project, pvc, r.Scheme); err != nil {
			return "", false, err
		}
		if err := r.Update(ctx, pvc); err != nil {
			return "", false, err
		}
	}
	return pvc.Name, false, nil
}

func ownedBy(obj, owner client.Object) bool {
	for _, ref := range obj.GetOwnerReferences() {
		if ref.UID == owner.GetUID() {
			return true
		}
	}
	return false
}

// legacyDatabaseClaim is the disk of a database agent's StatefulSet of the old name
// (its ResourceName), for its StatefulSet of the new name to mount: a database keeps
// its data across the move, as across a redeploy. "" when it never had one, or its
// StatefulSet already has its own. waiting while a pod of the old StatefulSet still
// runs: two database servers must never write one disk.
func (r *CanyonAgentReconciler) legacyDatabaseClaim(
	ctx context.Context, agent *canyonosv1alpha1.CanyonAgent, statefulSet *appsv1.StatefulSet,
) (claim string, waiting bool, err error) {
	if !statefulSet.CreationTimestamp.IsZero() {
		return builders.ClaimInUse(statefulSet), false, nil
	}
	legacy := builders.ResourceName(agent.Spec.AgentName)
	if legacy == agent.Name {
		return "", false, nil
	}
	pods := &corev1.PodList{}
	if err := r.List(ctx, pods, client.InNamespace(agent.Namespace), client.MatchingLabels{
		builders.LabelAgent: legacy, builders.LabelProject: agent.Spec.ProjectRef,
	}); err != nil {
		return "", false, err
	}
	if len(pods.Items) > 0 {
		return "", true, nil
	}
	pvc := &corev1.PersistentVolumeClaim{}
	err = r.Get(ctx, client.ObjectKey{Namespace: agent.Namespace, Name: builders.LegacyClaim(builders.DatabaseVolume, legacy)}, pvc)
	if apierrors.IsNotFound(err) {
		return "", false, nil
	}
	if err != nil {
		return "", false, err
	}
	if pvc.Labels[builders.LabelProject] != agent.Spec.ProjectRef || pvc.Labels[builders.LabelAgent] != legacy ||
		pvc.DeletionTimestamp != nil {
		return "", false, nil
	}
	return pvc.Name, false, nil
}
