package fetch

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestFetchText(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		_, _ = w.Write([]byte("hello"))
	}))
	defer srv.Close()
	res, err := Fetch(context.Background(), srv.URL, 1024, "test")
	if err != nil || res.Status != 200 || res.Text != "hello" || res.Data != nil || res.Truncated {
		t.Fatalf("res %+v err %v", res, err)
	}
}

func TestFetchBinaryTruncates(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/octet-stream")
		_, _ = w.Write([]byte(strings.Repeat("x", 100)))
	}))
	defer srv.Close()
	res, err := Fetch(context.Background(), srv.URL, 10, "test")
	if err != nil || len(res.Data) != 10 || res.Text != "" || !res.Truncated {
		t.Fatalf("res %+v err %v", res, err)
	}
}

func TestFetchRejectsNonHTTP(t *testing.T) {
	if _, err := Fetch(context.Background(), "file:///etc/passwd", 10, "test"); err == nil {
		t.Fatal("file URLs should be refused")
	}
}
