package main

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"strings"
	"time"

	"golang.org/x/term"

	"github.com/alfathandr/nyxholm/apps/gateway/internal/audit"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/auth"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/config"
	"github.com/alfathandr/nyxholm/apps/gateway/internal/store"
)

// admin creates an admin, or resets the password of an existing one:
//
//	gateway admin <email> [nama]
//
// The password comes from the terminal or stdin, never from an argument: arguments end up in the shell history.
func admin(args []string) error {
	if len(args) < 1 {
		return errors.New("pemakaian: gateway admin <email> [nama]")
	}
	cfg, err := config.Load(config.OS())
	if err != nil {
		return fmt.Errorf("konfigurasi tidak valid:\n%w", err)
	}
	password, err := readPassword()
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	st, err := store.Open(ctx, cfg.DatabaseURL)
	if err != nil {
		return err
	}
	defer func() { _ = st.Close() }()
	log := slog.New(slog.DiscardHandler)
	svc, err := auth.NewService(cfg, st, audit.New(st, log), log, auth.Cost{})
	if err != nil {
		return err
	}
	created, err := svc.Users.EnsureAdmin(ctx, args[0], strings.Join(args[1:], " "), password)
	switch {
	case errors.Is(err, auth.ErrEmail):
		return errors.New("alamat email tidak valid")
	case errors.Is(err, auth.ErrPasswordLength):
		return fmt.Errorf("password harus %d sampai %d karakter", auth.MinPassword, auth.MaxPassword)
	case errors.Is(err, auth.ErrEmailTaken):
		return errors.New("email ini sudah dipakai pengguna biasa")
	case err != nil:
		return err
	}
	email, _ := auth.NormalizeEmail(args[0])
	action, text := audit.ActionUserPassword, "Password admin diganti dan semua sesinya dicabut."
	if created {
		action, text = audit.ActionUserCreated, "Admin dibuat."
	}
	svc.Audit.Record(ctx, audit.Entry{Action: action, Outcome: audit.Success, Actor: "server", Detail: map[string]string{"user": email}})
	fmt.Println(text)
	return nil
}

// readPassword asks twice without echo on a terminal, and reads one line otherwise.
func readPassword() (string, error) {
	fd := int(os.Stdin.Fd())
	if !term.IsTerminal(fd) {
		line, err := bufio.NewReader(io.LimitReader(os.Stdin, 4096)).ReadString('\n')
		if err != nil && !errors.Is(err, io.EOF) {
			return "", err
		}
		return strings.TrimRight(line, "\r\n"), nil
	}
	ask := func(label string) (string, error) {
		fmt.Fprint(os.Stderr, label)
		b, err := term.ReadPassword(fd)
		fmt.Fprintln(os.Stderr)
		return string(b), err
	}
	first, err := ask("Password baru: ")
	if err != nil {
		return "", err
	}
	again, err := ask("Ulangi password: ")
	if err != nil {
		return "", err
	}
	if first != again {
		return "", errors.New("kedua password tidak sama")
	}
	return first, nil
}
