package monitor

import (
	"context"
	"crypto/tls"
	"errors"
	"net"
	"time"
)

// CertDays returns the days until the leaf certificate of domain:443 expires (SSL alerts, MON-04/UP-03).
func CertDays(ctx context.Context, domain string, allowLoopback bool) (int, error) {
	d := tls.Dialer{NetDialer: &net.Dialer{Timeout: 8 * time.Second}, Config: &tls.Config{ServerName: domain, MinVersion: tls.VersionTLS12}}
	conn, err := d.DialContext(ctx, "tcp", net.JoinHostPort(domain, "443"))
	if err != nil {
		return 0, err
	}
	defer func() { _ = conn.Close() }()
	certs := conn.(*tls.Conn).ConnectionState().PeerCertificates
	if len(certs) == 0 {
		return 0, errors.New("no certificate")
	}
	return int(time.Until(certs[0].NotAfter).Hours() / 24), nil
}
