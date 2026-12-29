/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package controller

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"sigs.k8s.io/controller-runtime/pkg/client"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
	"github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/internal/builders"
)

// RedisFor opens the Redis of a project, where the operator writes replica records
// and routing.
type RedisFor func(ctx context.Context, project *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error)

// RedisLogin names the password a project's pods sign in to its Redis with, for
// builders.StampRedisLogin.
type RedisLogin func(ctx context.Context, project *canyonosv1alpha1.CanyonProject) (string, error)

// RedisAdmin changes the users of a project's internal Redis live, signed in as the
// operator with a password from the project's Redis Secret (`secret`).
type RedisAdmin interface {
	// SetPasswords makes Redis accept exactly `accept` for each user (ACL SETUSER:
	// nothing restarts). Connections signed in already stay signed in, whatever their
	// password.
	SetPasswords(ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret,
		accept builders.RedisPasswordsByUser) error
	// MatchPasswords makes Redis accept exactly `accept` for each user it accepts
	// other passwords for, and says which users those were.
	MatchPasswords(ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret,
		accept builders.RedisPasswordsByUser) ([]string, error)
	// CloseConnectionsOlderThan closes every user's connections older than `age`, so
	// one made with a retired password ends (its client signs in again with a current
	// one).
	CloseConnectionsOlderThan(ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret,
		age time.Duration) error
	// CloseConnections closes every connection of `user`, whatever its age.
	CloseConnections(ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret,
		user string) error
}

// ProjectRedis keeps one client per project's Redis, opened again when its address,
// password or client certificate changes (a rotated password, a renewed certificate, a
// project switched to an external Redis).
type ProjectRedis struct {
	// Reader reads the password and certificate Secrets straight from the API server.
	Reader  client.Reader
	mu      sync.Mutex
	clients map[string]cachedRedis
}

type cachedRedis struct {
	fingerprint string
	client      *redis.Client
}

// For is a RedisFor.
func (p *ProjectRedis) For(ctx context.Context, project *canyonosv1alpha1.CanyonProject) (redis.Cmdable, error) {
	options, certificate, err := p.options(ctx, project, builders.RedisUserOperator)
	if err != nil {
		return nil, err
	}
	version := ""
	if certificate != nil {
		version = builders.SecretVersion(certificate)
	}
	fingerprint := fmt.Sprintf("%s\x00%s\x00%s\x00%t\x00%s", options.Addr, options.Username, options.Password,
		options.TLSConfig != nil, version)
	key := project.Namespace + "/" + project.Name

	p.mu.Lock()
	defer p.mu.Unlock()
	if p.clients == nil {
		p.clients = map[string]cachedRedis{}
	}
	if cached, ok := p.clients[key]; ok {
		if cached.fingerprint == fingerprint {
			return cached.client, nil
		}
		_ = cached.client.Close()
	}
	rdb := redis.NewClient(options)
	p.clients[key] = cachedRedis{fingerprint: fingerprint, client: rdb}
	return rdb, nil
}

// Login is a RedisLogin: RedisPasswordID for the operator's own Redis Secret; for an
// external Redis, the SecretVersion of the customer's, which changes with its password
// and tells nothing about it. Empty when an external Redis takes no password.
func (p *ProjectRedis) Login(ctx context.Context, project *canyonosv1alpha1.CanyonProject) (string, error) {
	secret, err := p.loginSecret(ctx, project)
	switch {
	case err != nil || secret == nil:
		return "", err
	case project.Spec.Redis.Mode == redisExternal:
		return builders.SecretVersion(secret), nil
	default:
		return builders.RedisPasswordID(secret), nil
	}
}

// SetPasswords is RedisAdmin's.
func (p *ProjectRedis) SetPasswords(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret,
	accept builders.RedisPasswordsByUser,
) error {
	return p.asOperator(ctx, project, secret, func(rdb *redis.Client) error {
		for _, user := range builders.RedisUsers {
			if err := setUser(ctx, rdb, user, accept[user]); err != nil {
				return err
			}
		}
		return nil
	})
}

// MatchPasswords is RedisAdmin's.
func (p *ProjectRedis) MatchPasswords(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret,
	accept builders.RedisPasswordsByUser,
) ([]string, error) {
	var changed []string
	err := p.asOperator(ctx, project, secret, func(rdb *redis.Client) (err error) {
		changed, err = matchPasswords(ctx, rdb, accept)
		return err
	})
	return changed, err
}

// matchPasswords is MatchPasswords on `rdb`, signed in as the operator.
func matchPasswords(ctx context.Context, rdb *redis.Client, accept builders.RedisPasswordsByUser) ([]string, error) {
	var changed []string
	for _, user := range builders.RedisUsers {
		reply, err := rdb.Do(ctx, "ACL", "GETUSER", user).Result()
		if err != nil && !errors.Is(err, redis.Nil) {
			return nil, err
		}
		if samePasswords(aclPasswords(reply), builders.RedisPasswordHashes(accept[user]...)) {
			continue
		}
		if err := setUser(ctx, rdb, user, accept[user]); err != nil {
			return nil, err
		}
		changed = append(changed, user)
	}
	return changed, nil
}

// refusedPermission is an error from Redis refusing a command the user may not run
// (NOPERM).
func refusedPermission(err error) bool {
	return redis.HasErrorPrefix(err, "NOPERM")
}

// setUser has Redis accept exactly `passwords` for `user`, with its permissions.
func setUser(ctx context.Context, rdb *redis.Client, user string, passwords []string) error {
	rule := builders.RedisUserRule(user, passwords...)
	command := make([]any, 0, 2+len(rule))
	command = append(command, "ACL", "SETUSER")
	for _, arg := range rule {
		command = append(command, arg)
	}
	return rdb.Do(ctx, command...).Err()
}

// aclPasswords are the password hashes in an ACL GETUSER reply: a map (RESP3) or a
// list of names and values (RESP2); none for a user Redis does not have.
func aclPasswords(reply any) []string {
	var value any
	switch fields := reply.(type) {
	case map[any]any:
		value = fields["passwords"]
	case []any:
		for i := 0; i+1 < len(fields); i += 2 {
			if fields[i] == "passwords" {
				value = fields[i+1]
			}
		}
	}
	listed, _ := value.([]any)
	hashes := make([]string, 0, len(listed))
	for _, hash := range listed {
		if text, ok := hash.(string); ok {
			hashes = append(hashes, text)
		}
	}
	return hashes
}

// samePasswords says whether two lists of password hashes hold the same ones.
func samePasswords(got, want []string) bool {
	return slices.Equal(slices.Compact(slices.Sorted(slices.Values(got))),
		slices.Compact(slices.Sorted(slices.Values(want))))
}

// CloseConnectionsOlderThan is RedisAdmin's.
func (p *ProjectRedis) CloseConnectionsOlderThan(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret, age time.Duration,
) error {
	// MAXAGE (Redis 7.4) in whole seconds, at least one; SKIPME (the default) spares
	// this connection.
	seconds := max(int64(age/time.Second), 1)
	return p.asOperator(ctx, project, secret, func(rdb *redis.Client) error {
		for _, user := range builders.RedisUsers {
			if err := rdb.Do(ctx, "CLIENT", "KILL", "USER", user, "MAXAGE", seconds).Err(); err != nil {
				return err
			}
		}
		return nil
	})
}

// CloseConnections is RedisAdmin's.
func (p *ProjectRedis) CloseConnections(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret, user string,
) error {
	return p.asOperator(ctx, project, secret, func(rdb *redis.Client) error {
		return rdb.Do(ctx, "CLIENT", "KILL", "USER", user).Err()
	})
}

// asOperator runs `do` on the project's internal Redis, over its mutual TLS as every
// other client, signed in as the operator with its password in `secret`, or its
// previous one when Redis refuses that: a rotation the operator stopped in, between
// Redis and the Secret, left Redis without the new one.
func (p *ProjectRedis) asOperator(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, secret *corev1.Secret,
	do func(*redis.Client) error,
) error {
	options, _, err := p.optionsWith(ctx, project, builders.RedisUserOperator, secret)
	if err != nil {
		return err
	}
	err = errors.New("no operator password to sign in with")
	for _, key := range []string{
		builders.RedisPasswordKey(builders.RedisUserOperator),
		builders.RedisPreviousPasswordKey(builders.RedisUserOperator),
	} {
		password := string(secret.Data[key])
		if password == "" {
			continue
		}
		rdb := redis.NewClient(&redis.Options{
			Addr: options.Addr, TLSConfig: options.TLSConfig,
			Username: builders.RedisUserOperator, Password: password,
			DialTimeout: 5 * time.Second, MaxRetries: -1,
		})
		err = do(rdb)
		_ = rdb.Close()
		if err == nil || !strings.HasPrefix(err.Error(), "WRONGPASS") {
			break
		}
	}
	if err != nil {
		return fmt.Errorf("the users of %s's Redis, as the operator: %w", project.Name, err)
	}
	return nil
}

// options says how to reach and log in to a project's Redis as `user` (one of
// builders.RedisUsers; an external Redis takes the customer's login instead), and the
// Secret with the client certificate it presents (builders.ClientTLSName), nil when
// the project's traffic is not mutual TLS.
func (p *ProjectRedis) options(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, user string,
) (*redis.Options, *corev1.Secret, error) {
	login, err := p.loginSecret(ctx, project)
	if err != nil {
		return nil, nil, err
	}
	return p.optionsWith(ctx, project, user, login)
}

// optionsWith is options with the password in `login`, loginSecret's Secret.
func (p *ProjectRedis) optionsWith(
	ctx context.Context, project *canyonosv1alpha1.CanyonProject, user string, login *corev1.Secret,
) (*redis.Options, *corev1.Secret, error) {
	host, port := builders.RedisHostPort(project)
	options := &redis.Options{Addr: fmt.Sprintf("%s:%d", host, port), ClientName: "canyonos-operator"}
	redisSpec := project.Spec.Redis
	if redisSpec.Mode == redisExternal && redisSpec.TLS {
		options.TLSConfig = &tls.Config{MinVersion: tls.VersionTLS12, ServerName: redisSpec.Host}
	}
	var certificate *corev1.Secret
	if builders.InternalTLS(project) {
		secret, err := p.secret(ctx, project.Namespace, builders.ClientTLSName(project.Name))
		if err != nil {
			return nil, nil, err
		}
		if options.TLSConfig, err = clientTLS(secret, host); err != nil {
			return nil, nil, err
		}
		certificate = secret
	}
	switch {
	case login == nil:
	case redisSpec.Mode == redisExternal:
		options.Password = string(login.Data[builders.ExternalRedisPasswordKey])
		options.Username = string(login.Data[builders.ExternalRedisUsernameKey])
	default:
		options.Password = string(login.Data[builders.RedisPasswordKey(user)])
		options.Username = user
	}
	return options, certificate, nil
}

// clientTLS presents the certificate in `secret` and trusts only a server at `host`
// whose certificate the project's CA signed.
func clientTLS(secret *corev1.Secret, host string) (*tls.Config, error) {
	pair, err := tls.X509KeyPair(secret.Data[builders.TLSCertKey], secret.Data[builders.TLSKeyKey])
	if err != nil {
		return nil, fmt.Errorf("the certificate in Secret %s/%s: %w", secret.Namespace, secret.Name, err)
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(secret.Data[builders.TLSCAKey]) {
		return nil, errors.New("the CA certificate in Secret " + secret.Namespace + "/" + secret.Name + " is not PEM")
	}
	return &tls.Config{
		MinVersion: tls.VersionTLS12, ServerName: host, RootCAs: roots, Certificates: []tls.Certificate{pair},
	}, nil
}

// loginSecret is the Secret with the password (and optional username) the project's
// pods log in to its Redis with: the operator's for its own Redis, the customer's for
// an external one, or nil when an external Redis takes no password.
func (p *ProjectRedis) loginSecret(ctx context.Context, project *canyonosv1alpha1.CanyonProject) (*corev1.Secret, error) {
	name := builders.RedisName(project.Name)
	if project.Spec.Redis.Mode == redisExternal {
		if project.Spec.Redis.PasswordSecretRef == "" {
			return nil, nil
		}
		name = project.Spec.Redis.PasswordSecretRef
	}
	return p.secret(ctx, project.Namespace, name)
}

func (p *ProjectRedis) secret(ctx context.Context, namespace, name string) (*corev1.Secret, error) {
	secret := &corev1.Secret{}
	err := p.Reader.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, secret)
	if apierrors.IsNotFound(err) {
		return nil, fmt.Errorf("the Redis Secret %s/%s does not exist", namespace, name)
	}
	return secret, err
}
