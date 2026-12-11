/*
SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
SPDX-License-Identifier: AGPL-3.0-only
*/

package builders

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"net"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	canyonosv1alpha1 "github.com/CanyonCodeCoreAI/canyonos-internal/packages/operator/api/v1alpha1"
)

// A project's internal traffic is mutual TLS, as a workflow group's is on Docker: its
// Redis takes only TLS with a client certificate its CA signed, gRPC between replicas
// is mutual TLS, and the dashboard reaches its Redis with a certificate of its own. The
// operator keeps the project's CA in a Secret only it reads, and signs a certificate
// for each part into a Secret of its own, which that part's pods read through their
// environment (or Redis, as files). A project on a customer's external Redis keeps its
// traffic as before: its Redis is not the operator's to make TLS-only.

const (
	// TLSCAKey, TLSCertKey and TLSKeyKey are the keys of a part's certificate Secret.
	TLSCAKey   = "ca.crt"
	TLSCertKey = "tls.crt"
	TLSKeyKey  = "tls.key"
	// CAKeyKey is the CA's key, in TLSCAName only.
	CAKeyKey = "ca.key"
	// TLSComponent is the app.kubernetes.io/name label of the project's CA and
	// certificate Secrets.
	TLSComponent = "canyonos-tls"
	// TLSAnnotation on a pod template is the SecretVersion of the certificate its pods
	// use, so a renewed certificate restarts them.
	TLSAnnotation = "canyonos.canyoncode.ai/tls"

	// The variables core reads its certificate from (controller/utils/internal_tls.py),
	// as base64 of the PEM, as on Docker: every core since internal TLS reads them so,
	// the pinned image of a project deployed before this operator included. A part's
	// Secret holds them under these keys too, beside the PEM files.
	envTLSCACert = "CANYONOS_TLS_CA_CERT"
	envTLSCert   = "CANYONOS_TLS_CERT"
	envTLSKey    = "CANYONOS_TLS_KEY"

	caValidity = 10 * 365 * 24 * time.Hour
	// A part's certificate is renewed once it has less than renewBefore left.
	leafValidity = 365 * 24 * time.Hour
	renewBefore  = 30 * 24 * time.Hour

	volumeTLS    = "tls"
	redisTLSPath = "/etc/redis-tls"
)

// The suffixes of the project's CA and certificate Secrets, named after the project
// (ObjectName) as its other objects are, so several projects share a namespace.
const (
	tlsCASuffix       = "canyonos-tls-ca"
	redisTLSSuffix    = "canyonos-tls-redis"
	gcTLSSuffix       = "canyonos-tls-gc"
	endpointTLSSuffix = "canyonos-tls-endpoint"
	clientTLSSuffix   = "canyonos-tls-client"
)

// TLSCAName is project p's CA, its certificate and key; no pod reads it.
func TLSCAName(p string) string { return ObjectName(p, tlsCASuffix) }

// RedisTLSName is the certificate Secret of project p's Redis.
func RedisTLSName(p string) string { return ObjectName(p, redisTLSSuffix) }

// GCTLSName is the certificate Secret of project p's global controller.
func GCTLSName(p string) string { return ObjectName(p, gcTLSSuffix) }

// EndpointTLSName is the certificate Secret of project p's endpoint.
func EndpointTLSName(p string) string { return ObjectName(p, endpointTLSSuffix) }

// ClientTLSName is the certificate of project p's clients from outside it: the
// operator, which writes replicas and routing to its Redis, and the cluster dashboard's
// API, which reads it and calls its endpoint (the operator lists it for the dashboard).
func ClientTLSName(p string) string { return ObjectName(p, clientTLSSuffix) }

// ClientTLSNames name the outside clients' certificate; no one dials them.
func ClientTLSNames(*canyonosv1alpha1.CanyonProject) []string {
	return []string{"canyonos-client"}
}

// AgentTLSName is the certificate Secret of an agent's pods, under a prefix of its own,
// so an agent named "redis" cannot take Redis's. Its CanyonAgent's name carries the
// project's.
func AgentTLSName(agent *canyonosv1alpha1.CanyonAgent) string {
	return "canyonos-tls-agent-" + agent.Name
}

// InternalTLS is whether the project's internal traffic is mutual TLS: when the
// operator runs its Redis.
func InternalTLS(p *canyonosv1alpha1.CanyonProject) bool {
	return p.Spec.Redis.Mode != RedisModeExternal
}

// RedisTLSNames are the names a client reaches the project's Redis by.
func RedisTLSNames(p *canyonosv1alpha1.CanyonProject) []string {
	return []string{
		RedisName(p.Name),
		RedisName(p.Name) + "." + p.Namespace,
		RedisName(p.Name) + "." + p.Namespace + ".svc",
		RedisName(p.Name) + "-0." + RedisName(p.Name) + "." + p.Namespace + ".svc",
	}
}

// GCTLSNames are the global controller's names.
func GCTLSNames(p *canyonosv1alpha1.CanyonProject) []string {
	return []string{GCName(p.Name), GCName(p.Name) + "." + p.Namespace + ".svc"}
}

// EndpointTLSNames cover every endpoint pod, by its stable name on its headless Service.
func EndpointTLSNames(p *canyonosv1alpha1.CanyonProject) []string {
	return []string{"*." + EndpointWorkload(p.Name) + "." + p.Namespace + ".svc"}
}

// AgentTLSNames cover every pod of the agent, by its stable name on its headless
// Service (acme-helloagent-0.acme-helloagent.<namespace>.svc), the address its callers dial.
func AgentTLSNames(agent *canyonosv1alpha1.CanyonAgent) []string {
	return []string{"*." + agent.Name + "." + agent.Namespace + ".svc"}
}

// NewCA makes a project's CA: an EC P-256 key and its self-signed certificate, as PEM.
func NewCA(name string, now time.Time) (certPEM, keyPEM []byte, err error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, err
	}
	serial, err := serialNumber()
	if err != nil {
		return nil, nil, err
	}
	template := &x509.Certificate{
		SerialNumber:          serial,
		Subject:               pkix.Name{CommonName: name},
		NotBefore:             now.Add(-time.Hour),
		NotAfter:              now.Add(caValidity),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
		MaxPathLenZero:        true,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		return nil, nil, err
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return nil, nil, err
	}
	return pemBlock("CERTIFICATE", der), pemBlock("PRIVATE KEY", keyDER), nil
}

// SignLeaf signs a new key's certificate with the CA, valid as a server and as a client
// for the DNS `names` and the pod's own loopback, which its processes dial (an agent's
// calls reach its controller at localhost), as core signs one on Docker. Returns PEM.
func SignLeaf(caCertPEM, caKeyPEM []byte, names []string, now time.Time) (certPEM, keyPEM []byte, err error) {
	caCert, caKey, err := parseCA(caCertPEM, caKeyPEM)
	if err != nil {
		return nil, nil, err
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, err
	}
	serial, err := serialNumber()
	if err != nil {
		return nil, nil, err
	}
	dnsNames := append(append([]string{}, names...), "localhost")
	template := &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: dnsNames[0]},
		DNSNames:     dnsNames,
		IPAddresses:  []net.IP{net.IPv4(127, 0, 0, 1), net.IPv6loopback},
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     now.Add(leafValidity),
		KeyUsage:     x509.KeyUsageDigitalSignature | x509.KeyUsageKeyAgreement,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth, x509.ExtKeyUsageClientAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, template, caCert, &key.PublicKey, caKey)
	if err != nil {
		return nil, nil, err
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return nil, nil, err
	}
	return pemBlock("CERTIFICATE", der), pemBlock("PRIVATE KEY", keyDER), nil
}

// LeafCurrent is whether a part's certificate Secret holds a certificate the CA signed
// for exactly `names`, with more than renewBefore left; otherwise it is signed again.
func LeafCurrent(secret *corev1.Secret, caCertPEM []byte, names []string, now time.Time) bool {
	if secret == nil || !bytes.Equal(secret.Data[TLSCAKey], caCertPEM) {
		return false
	}
	block, _ := pem.Decode(secret.Data[TLSCertKey])
	if block == nil {
		return false
	}
	cert, err := x509.ParseCertificate(block.Bytes)
	if err != nil || now.Add(renewBefore).After(cert.NotAfter) {
		return false
	}
	for env, key := range tlsEnvKeys {
		if !bytes.Equal(secret.Data[env], base64PEM(secret.Data[key])) {
			return false
		}
	}
	want := append(append([]string{}, names...), "localhost")
	if len(cert.DNSNames) != len(want) {
		return false
	}
	for i, name := range want {
		if cert.DNSNames[i] != name {
			return false
		}
	}
	return true
}

// CASecret holds the project's CA.
func CASecret(p *canyonosv1alpha1.CanyonProject, certPEM, keyPEM []byte) *corev1.Secret {
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: TLSCAName(p.Name), Namespace: p.Namespace, Labels: ProjectLabels(p, TLSComponent)},
		Type:       corev1.SecretTypeOpaque,
		Data:       map[string][]byte{TLSCAKey: certPEM, CAKeyKey: keyPEM},
	}
}

// LeafSecret holds one part's certificate, its key and the CA's certificate, never the
// CA's key: as PEM files, and as the base64 its pods' variables take (TLSEnv).
func LeafSecret(p *canyonosv1alpha1.CanyonProject, name string, caCertPEM, certPEM, keyPEM []byte) *corev1.Secret {
	data := map[string][]byte{TLSCAKey: caCertPEM, TLSCertKey: certPEM, TLSKeyKey: keyPEM}
	for env, key := range tlsEnvKeys {
		data[env] = base64PEM(data[key])
	}
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: p.Namespace, Labels: ProjectLabels(p, TLSComponent)},
		Type:       corev1.SecretTypeTLS,
		Data:       data,
	}
}

// tlsEnvKeys is the PEM file behind each certificate variable.
var tlsEnvKeys = map[string]string{envTLSCACert: TLSCAKey, envTLSCert: TLSCertKey, envTLSKey: TLSKeyKey}

func base64PEM(pemBytes []byte) []byte {
	return []byte(base64.StdEncoding.EncodeToString(pemBytes))
}

// TLSEnv gives a CanyonOS container of project p its certificate from the Secret
// `secret`, in the variables core reads, as the global controller gives one to each
// container on Docker; none when p's traffic is not TLS.
func TLSEnv(p *canyonosv1alpha1.CanyonProject, secret string) []corev1.EnvVar {
	if !InternalTLS(p) {
		return nil
	}
	env := make([]corev1.EnvVar, 0, 3)
	for _, name := range []string{envTLSCACert, envTLSCert, envTLSKey} {
		env = append(env, secretEnv(name, secret, name, false))
	}
	return env
}

// StampTLS marks a pod template with the SecretVersion of the certificate its pods use
// (TLSAnnotation); nothing when version is empty.
func StampTLS(template *corev1.PodTemplateSpec, version string) {
	if version == "" {
		return
	}
	if template.Annotations == nil {
		template.Annotations = map[string]string{}
	}
	template.Annotations[TLSAnnotation] = version
}

func parseCA(certPEM, keyPEM []byte) (*x509.Certificate, any, error) {
	certBlock, _ := pem.Decode(certPEM)
	keyBlock, _ := pem.Decode(keyPEM)
	if certBlock == nil || keyBlock == nil {
		return nil, nil, errors.New("the project's CA Secret holds no PEM certificate and key")
	}
	cert, err := x509.ParseCertificate(certBlock.Bytes)
	if err != nil {
		return nil, nil, fmt.Errorf("the project's CA certificate: %w", err)
	}
	key, err := x509.ParsePKCS8PrivateKey(keyBlock.Bytes)
	if err != nil {
		return nil, nil, fmt.Errorf("the project's CA key: %w", err)
	}
	return cert, key, nil
}

func serialNumber() (*big.Int, error) {
	return rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 127))
}

func pemBlock(kind string, der []byte) []byte {
	return pem.EncodeToMemory(&pem.Block{Type: kind, Bytes: der})
}
