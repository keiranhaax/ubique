// Command ubique-agent serves one machine's files, searches and processes to the
// Ubique hub over Tailscale.
package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"ubique/agent/internal/server"
)

const usageText = "usage: ubique-agent serve [--config path] | enable [--config path] | gen-token --out path [--force] | version"

func main() { os.Exit(run(os.Args[1:], os.Stdout, os.Stderr)) }

func run(args []string, stdout, stderr io.Writer) int {
	commands := map[string]func([]string, io.Writer) error{
		"serve": serve, "enable": enable, "gen-token": genToken, "version": version,
	}
	if len(args) == 0 || commands[args[0]] == nil {
		fmt.Fprintln(stderr, usageText)
		return 2
	}
	if err := commands[args[0]](args[1:], stdout); err != nil {
		fmt.Fprintln(stderr, "ubique-agent:", err)
		return 1
	}
	return 0
}

func version(_ []string, stdout io.Writer) error {
	_, err := fmt.Fprintln(stdout, server.Version)
	return err
}

func loadConfig(name string, args []string) (server.Config, error) {
	home, _ := os.UserHomeDir()
	fset := flag.NewFlagSet(name, flag.ContinueOnError)
	path := fset.String("config", filepath.Join(home, ".config", "ubique-agent", "config.json"), "path to config.json")
	if err := fset.Parse(args); err != nil {
		return server.Config{}, err
	}
	return server.LoadConfig(*path)
}

func serve(args []string, _ io.Writer) error {
	cfg, err := loadConfig("serve", args)
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	return serveContext(ctx, cfg, server.Options{}, nil)
}

// serveContext runs the agent until ctx ends; ready, when set, gets the listening address.
func serveContext(ctx context.Context, cfg server.Config, opt server.Options, ready func(net.Addr)) error {
	srv, err := server.New(cfg, opt)
	if err != nil {
		return err
	}
	defer srv.Close()
	ln, err := server.ListenWithRetry(ctx, cfg.Listen, log.Printf)
	if err != nil {
		return err
	}
	hs := &http.Server{
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
		WriteTimeout:      time.Duration(cfg.MaxWaitMs)*time.Millisecond + 60*time.Second,
		IdleTimeout:       2 * time.Minute,
	}
	go func() {
		<-ctx.Done()
		sctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = hs.Shutdown(sctx)
	}()
	log.Printf("ubique-agent %s serving %s as %q (boot %s)", server.Version, ln.Addr(), cfg.DeviceID, srv.BootID())
	if ready != nil {
		ready(ln.Addr())
	}
	if err := hs.Serve(ln); !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

func enable(args []string, stdout io.Writer) error {
	cfg, err := loadConfig("enable", args)
	if err != nil {
		return err
	}
	if err := server.Enable(cfg.StateDir); err != nil {
		return err
	}
	_, err = fmt.Fprintln(stdout, "remote access enabled")
	return err
}

func genToken(args []string, stdout io.Writer) error {
	fset := flag.NewFlagSet("gen-token", flag.ContinueOnError)
	out := fset.String("out", "", "file to write the new token to (mode 0600)")
	force := fset.Bool("force", false, "replace an existing token file")
	if err := fset.Parse(args); err != nil {
		return err
	}
	if *out == "" {
		return errors.New("--out is required")
	}
	if err := writeToken(*out, *force); err != nil {
		return err
	}
	_, err := fmt.Fprintf(stdout, "wrote a new token to %s\n", *out)
	return err
}

// writeToken writes 32 random bytes as hex to path with mode 0600. It refuses
// to replace an existing file unless force is set.
func writeToken(path string, force bool) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	flags := os.O_WRONLY | os.O_CREATE | os.O_EXCL
	if force {
		flags = os.O_WRONLY | os.O_CREATE | os.O_TRUNC
	}
	f, err := os.OpenFile(path, flags, 0o600)
	if errors.Is(err, fs.ErrExist) {
		return fmt.Errorf("%s exists; pass --force to replace it", path)
	}
	if err != nil {
		return err
	}
	_, err = fmt.Fprintln(f, randomToken())
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Chmod(path, 0o600)
	}
	return err
}

func randomToken() string {
	b := make([]byte, 32)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}
