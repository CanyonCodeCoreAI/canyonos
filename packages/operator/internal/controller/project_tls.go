/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"fmt"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
)

// projectTLS is the SecretVersion of each project part's certificate, for
// builders.StampTLS; all empty for a project whose traffic is not TLS.
type projectTLS struct {
	redis, gc, endpoint string
}

// reconcileTLS keeps the project's CA and the certificates of its Redis, global
// controller, endpoint and outside clients (the operator and the dashboard), each in a
// Secret of its own (builders/tls.go). Nothing for a project on an external Redis.
func (r *CanyonProjectReconciler) reconcileTLS(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject,
) (projectTLS, error) {
	if !builders.InternalTLS(project) {
		return projectTLS{}, nil
	}
	ca, err := ensureCA(ctx, r.Client, r.APIReader, r.Scheme, project)
	if err != nil {
		return projectTLS{}, err
	}
	versions := projectTLS{}
	for _, part := range []struct {
		name    string
		names   []string
		version *string
	}{
		{builders.RedisTLSName(project.Name), builders.RedisTLSNames(project), &versions.redis},
		{builders.GCTLSName(project.Name), builders.GCTLSNames(project), &versions.gc},
		{builders.EndpointTLSName(project.Name), builders.EndpointTLSNames(project), &versions.endpoint},
		{builders.ClientTLSName(project.Name), builders.ClientTLSNames(project), nil},
	} {
		secret, err := ensureLeaf(ctx, r.Client, r.APIReader, r.Scheme, project, project, ca, part.name, part.names)
		if err != nil {
			return projectTLS{}, err
		}
		if part.version != nil {
			*part.version = builders.SecretVersion(secret)
		}
	}
	return versions, nil
}

// ensureCA returns the project's CA Secret, making the CA the first time: the project's
// controller or an agent's, whichever comes first. It is never replaced: deleting the
// Secret rotates the CA, and every certificate is then signed again by the new one
// (ensureLeaf), restarting every pod.
func ensureCA(
	ctx context.Context, c client.Client, reader client.Reader, scheme *runtime.Scheme,
	project *canyonosv1alpha1.CanyonProject,
) (*corev1.Secret, error) {
	secret := &corev1.Secret{}
	key := client.ObjectKey{Namespace: project.Namespace, Name: builders.TLSCAName(project.Name)}
	err := reader.Get(ctx, key, secret)
	if err == nil {
		if !metav1.IsControlledBy(secret, project) {
			return nil, notOurs("Secret", key.Name)
		}
		return secret, nil
	}
	if !apierrors.IsNotFound(err) {
		return nil, err
	}
	certPEM, keyPEM, err := builders.NewCA(project.Namespace+" CanyonOS CA", time.Now())
	if err != nil {
		return nil, err
	}
	secret = builders.CASecret(project, certPEM, keyPEM)
	if err := controllerutil.SetControllerReference(project, secret, scheme); err != nil {
		return nil, err
	}
	err = c.Create(ctx, secret)
	if apierrors.IsAlreadyExists(err) {
		// The other controller made it first.
		secret = &corev1.Secret{}
		err = reader.Get(ctx, key, secret)
	}
	if err != nil {
		return nil, err
	}
	return secret, nil
}

// ensureLeaf returns the certificate Secret `name`, owned by `owner`, signing a new
// certificate for `names` when it has none, or one for other names, by another CA, or
// close to expiring (builders.LeafCurrent).
func ensureLeaf(
	ctx context.Context, c client.Client, reader client.Reader, scheme *runtime.Scheme,
	project *canyonosv1alpha1.CanyonProject, owner client.Object, ca *corev1.Secret, name string, names []string,
) (*corev1.Secret, error) {
	now := time.Now()
	caCert := ca.Data[builders.TLSCAKey]
	secret := &corev1.Secret{}
	err := reader.Get(ctx, client.ObjectKey{Namespace: project.Namespace, Name: name}, secret)
	switch {
	case apierrors.IsNotFound(err):
		secret = nil
	case err != nil:
		return nil, err
	case !metav1.IsControlledBy(secret, owner):
		return nil, notOurs("Secret", name)
	case builders.LeafCurrent(secret, caCert, names, now):
		return secret, nil
	}

	certPEM, keyPEM, err := builders.SignLeaf(caCert, ca.Data[builders.CAKeyKey], names, now)
	if err != nil {
		return nil, err
	}
	want := builders.LeafSecret(project, name, caCert, certPEM, keyPEM)
	if secret == nil {
		if err := controllerutil.SetControllerReference(owner, want, scheme); err != nil {
			return nil, err
		}
		if err := c.Create(ctx, want); err != nil {
			return nil, err
		}
		return want, nil
	}
	secret.Labels = want.Labels
	secret.Data = want.Data
	if err := c.Update(ctx, secret); err != nil {
		return nil, err
	}
	return secret, nil
}

func notOurs(kind, name string) error {
	return fmt.Errorf("%s %q already exists and is not managed by CanyonOS; rename or remove it", kind, name)
}
