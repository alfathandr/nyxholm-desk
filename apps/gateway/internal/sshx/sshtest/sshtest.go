// Package sshtest is an in-process SSH server for tests and the end-to-end binary. Its "shell" echoes each
// line as "echo:<line>", prints "bye" and exits with status 3 on "exit", and supports direct-tcpip so it can
// act as a jump host.
package sshtest

import (
	"bufio"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/pem"
	"errors"
	"net"
	"os"
	"os/exec"
	"strconv"
	"sync"
	"testing"

	"github.com/pkg/sftp"
	"golang.org/x/crypto/ssh"
)

// Server is a running test server.
type Server struct {
	Addr     string
	Host     string
	Port     int
	HostKey  ssh.Signer
	Password string // accepted password ("" = password auth disabled)
	UserKeys []ssh.PublicKey
	// RequireBoth demands a valid key and then the password.
	RequireBoth bool
	// Interactive, if set, enables keyboard-interactive with this single-question answer.
	Interactive string
	// Home is the HOME used for exec requests (empty = os.TempDir()).
	Home string

	ln   net.Listener
	mu   sync.Mutex
	Logs []string
	// RemoteListen records addresses opened for remote forwards (tests).
	RemoteListen []string
}

// NewKey returns an Ed25519 private key in OpenSSH PEM form and its public key.
func NewKey(passphrase string) (pemKey string, pub ssh.PublicKey) {
	pk, sk, _ := ed25519.GenerateKey(rand.Reader)
	var blk *pem.Block
	var err error
	if passphrase == "" {
		blk, err = ssh.MarshalPrivateKey(sk, "")
	} else {
		blk, err = ssh.MarshalPrivateKeyWithPassphrase(sk, "", []byte(passphrase))
	}
	if err != nil {
		panic(err)
	}
	sp, _ := ssh.NewPublicKey(pk)
	return string(pem.EncodeToMemory(blk)), sp
}

// Start launches a server on 127.0.0.1 with a random port.
func Start(password string, keys ...ssh.PublicKey) *Server {
	_, sk, _ := ed25519.GenerateKey(rand.Reader)
	signer, _ := ssh.NewSignerFromKey(sk)
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		panic(err)
	}
	a := ln.Addr().(*net.TCPAddr)
	s := &Server{Addr: ln.Addr().String(), Host: "127.0.0.1", Port: a.Port, HostKey: signer, Password: password, UserKeys: keys, ln: ln}
	go s.serve()
	return s
}

// StartT starts a server and stops it with the test.
func StartT(t testing.TB, password string, keys ...ssh.PublicKey) *Server {
	s := Start(password, keys...)
	t.Cleanup(s.Close)
	return s
}

// SetInteractive enables keyboard-interactive with the given expected answer.
func (s *Server) SetInteractive(answer string) { s.mu.Lock(); s.Interactive = answer; s.mu.Unlock() }

// SetRequireBoth demands key and password.
func (s *Server) SetRequireBoth(v bool) { s.mu.Lock(); s.RequireBoth = v; s.mu.Unlock() }

// Fingerprint is the host key's SHA256 fingerprint.
func (s *Server) Fingerprint() string { return ssh.FingerprintSHA256(s.HostKey.PublicKey()) }

// Close stops the listener.
func (s *Server) Close() { _ = s.ln.Close() }

// RotateHostKey replaces the host key (simulates a changed fingerprint).
func (s *Server) RotateHostKey() {
	_, sk, _ := ed25519.GenerateKey(rand.Reader)
	signer, _ := ssh.NewSignerFromKey(sk)
	s.mu.Lock()
	s.HostKey = signer
	s.mu.Unlock()
}

func (s *Server) config() *ssh.ServerConfig {
	cfg := &ssh.ServerConfig{}
	s.mu.Lock()
	both, interactive := s.RequireBoth, s.Interactive
	s.mu.Unlock()
	if both {
		cfg.PublicKeyCallback = func(_ ssh.ConnMetadata, k ssh.PublicKey) (*ssh.Permissions, error) {
			if s.keyOK(k) {
				return nil, &ssh.PartialSuccessError{Next: ssh.ServerAuthCallbacks{PasswordCallback: func(_ ssh.ConnMetadata, p []byte) (*ssh.Permissions, error) {
					if string(p) == s.Password {
						return nil, nil
					}
					return nil, ssh.ErrNoAuth
				}}}
			}
			return nil, ssh.ErrNoAuth
		}
	} else {
		if s.Password != "" {
			cfg.PasswordCallback = func(_ ssh.ConnMetadata, p []byte) (*ssh.Permissions, error) {
				if string(p) == s.Password {
					return nil, nil
				}
				return nil, ssh.ErrNoAuth
			}
		}
		if len(s.UserKeys) > 0 {
			cfg.PublicKeyCallback = func(_ ssh.ConnMetadata, k ssh.PublicKey) (*ssh.Permissions, error) {
				if s.keyOK(k) {
					return nil, nil
				}
				return nil, ssh.ErrNoAuth
			}
		}
	}
	if interactive != "" {
		cfg.KeyboardInteractiveCallback = func(_ ssh.ConnMetadata, ch ssh.KeyboardInteractiveChallenge) (*ssh.Permissions, error) {
			ans, err := ch("", "otp", []string{"Code: "}, []bool{false})
			if err != nil || len(ans) != 1 || ans[0] != interactive {
				return nil, ssh.ErrNoAuth
			}
			return nil, nil
		}
	}
	s.mu.Lock()
	cfg.AddHostKey(s.HostKey)
	s.mu.Unlock()
	return cfg
}

func (s *Server) keyOK(k ssh.PublicKey) bool {
	for _, u := range s.UserKeys {
		if string(u.Marshal()) == string(k.Marshal()) {
			return true
		}
	}
	return false
}

func (s *Server) serve() {
	for {
		c, err := s.ln.Accept()
		if err != nil {
			return
		}
		go s.handle(c)
	}
}

func (s *Server) handle(nc net.Conn) {
	conn, chans, reqs, err := ssh.NewServerConn(nc, s.config())
	if err != nil {
		_ = nc.Close()
		return
	}
	defer func() { _ = conn.Close() }()
	go s.globalRequests(conn, reqs)
	for nch := range chans {
		switch nch.ChannelType() {
		case "session":
			ch, creqs, err := nch.Accept()
			if err != nil {
				continue
			}
			go s.session(ch, creqs, conn.User())
		case "direct-tcpip":
			var d struct {
				Host string
				Port uint32
				OA   string
				OP   uint32
			}
			if ssh.Unmarshal(nch.ExtraData(), &d) != nil {
				_ = nch.Reject(ssh.ConnectionFailed, "bad")
				continue
			}
			out, err := net.Dial("tcp", net.JoinHostPort(d.Host, strconv.Itoa(int(d.Port))))
			if err != nil {
				_ = nch.Reject(ssh.ConnectionFailed, err.Error())
				continue
			}
			ch, creqs, _ := nch.Accept()
			go ssh.DiscardRequests(creqs)
			go pipe(ch, out)
		default:
			_ = nch.Reject(ssh.UnknownChannelType, "no")
		}
	}
}

func pipe(ch ssh.Channel, c net.Conn) {
	done := make(chan struct{}, 2)
	go func() { _, _ = copyAll(c, ch); done <- struct{}{} }()
	go func() { _, _ = copyAll(ch, c); done <- struct{}{} }()
	<-done
	_ = ch.Close()
	_ = c.Close()
}

func copyAll(dst interface{ Write([]byte) (int, error) }, src interface{ Read([]byte) (int, error) }) (int64, error) {
	var n int64
	buf := make([]byte, 32<<10)
	for {
		r, err := src.Read(buf)
		if r > 0 {
			w, werr := dst.Write(buf[:r])
			n += int64(w)
			if werr != nil {
				return n, werr
			}
		}
		if err != nil {
			return n, err
		}
	}
}

func (s *Server) session(ch ssh.Channel, reqs <-chan *ssh.Request, user string) {
	defer func() { _ = ch.Close() }()
	for r := range reqs {
		switch r.Type {
		case "pty-req", "env", "window-change", "auth-agent-req@openssh.com":
			if r.WantReply {
				_ = r.Reply(true, nil)
			}
		case "shell":
			if r.WantReply {
				_ = r.Reply(true, nil)
			}
			_, _ = ch.Write([]byte("welcome " + user + "\r\n$ "))
			sc := bufio.NewScanner(ch)
			sc.Split(splitCRLF)
			for sc.Scan() {
				line := sc.Text()
				s.mu.Lock()
				s.Logs = append(s.Logs, line)
				s.mu.Unlock()
				if line == "exit" {
					_, _ = ch.Write([]byte("bye\r\n"))
					_, _ = ch.SendRequest("exit-status", false, []byte{0, 0, 0, 3})
					return
				}
				_, _ = ch.Write([]byte("echo:" + line + "\r\n$ "))
			}
			return
		case "subsystem":
			var p struct{ Name string }
			_ = ssh.Unmarshal(r.Payload, &p)
			if p.Name != "sftp" {
				if r.WantReply {
					_ = r.Reply(false, nil)
				}
				continue
			}
			if r.WantReply {
				_ = r.Reply(true, nil)
			}
			opts := []sftp.ServerOption{}
			if s.Home != "" {
				opts = append(opts, sftp.WithServerWorkingDirectory(s.Home))
			}
			srv, err := sftp.NewServer(ch, opts...)
			if err == nil {
				_ = srv.Serve()
			}
			return
		case "exec":
			var p struct{ Command string }
			_ = ssh.Unmarshal(r.Payload, &p)
			if r.WantReply {
				_ = r.Reply(true, nil)
			}
			s.runExec(ch, p.Command)
			return
		default:
			if r.WantReply {
				_ = r.Reply(false, nil)
			}
		}
	}
}

func (s *Server) runExec(ch ssh.Channel, command string) {
	home := s.Home
	if home == "" {
		home = os.TempDir()
	}
	cmd := exec.Command("sh", "-c", command) // #nosec G204 -- test support: runs only commands the test itself sends
	cmd.Env = []string{"HOME=" + home, "PATH=" + os.Getenv("PATH")}
	cmd.Stdin, cmd.Stdout, cmd.Stderr = ch, ch, ch.Stderr()
	code := 0
	if err := cmd.Run(); err != nil {
		code = 1
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			code = ee.ExitCode()
		}
	}
	_, _ = ch.SendRequest("exit-status", false, []byte{0, 0, 0, byte(code)})
}

// splitCRLF ends a line at \r or \n (a real tty turns Enter's \r into \n; this server has no tty).
func splitCRLF(data []byte, atEOF bool) (int, []byte, error) {
	for i, b := range data {
		if b == '\r' || b == '\n' {
			return i + 1, data[:i], nil
		}
	}
	if atEOF && len(data) > 0 {
		return len(data), data, nil
	}
	return 0, nil, nil
}

// globalRequests supports remote port forwarding ("tcpip-forward"): it listens on the server side and opens a
// "forwarded-tcpip" channel back to the client for every accepted connection.
func (s *Server) globalRequests(conn *ssh.ServerConn, reqs <-chan *ssh.Request) {
	for r := range reqs {
		if r.Type != "tcpip-forward" {
			if r.WantReply {
				_ = r.Reply(false, nil)
			}
			continue
		}
		var p struct {
			Host string
			Port uint32
		}
		if ssh.Unmarshal(r.Payload, &p) != nil {
			_ = r.Reply(false, nil)
			continue
		}
		ln, err := net.Listen("tcp", "127.0.0.1:"+strconv.Itoa(int(p.Port)))
		if err != nil {
			_ = r.Reply(false, nil)
			continue
		}
		port := uint32(ln.Addr().(*net.TCPAddr).Port) // #nosec G115 -- a TCP port
		s.mu.Lock()
		s.RemoteListen = append(s.RemoteListen, ln.Addr().String())
		s.mu.Unlock()
		_ = r.Reply(true, ssh.Marshal(struct{ Port uint32 }{port}))
		go func() {
			defer func() { _ = ln.Close() }()
			for {
				c, err := ln.Accept()
				if err != nil {
					return
				}
				go func() {
					ch, reqs, err := conn.OpenChannel("forwarded-tcpip", ssh.Marshal(struct {
						Host  string
						Port  uint32
						OAddr string
						OPort uint32
					}{p.Host, port, "127.0.0.1", 1}))
					if err != nil {
						_ = c.Close()
						return
					}
					go ssh.DiscardRequests(reqs)
					pipe(ch, c)
				}()
			}
		}()
	}
}
