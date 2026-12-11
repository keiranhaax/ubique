package fetch

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestFetchRedirectLimitAndBadURL(t *testing.T) {
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, srv.URL+"/again", http.StatusFound)
	}))
	defer srv.Close()
	if _, err := Fetch(context.Background(), srv.URL, 10, "test"); err == nil || !strings.Contains(err.Error(), "too many redirects") {
		t.Fatalf("redirect loop: %v", err)
	}
	if _, err := Fetch(context.Background(), "http://%zz", 10, "test"); err == nil {
		t.Fatal("a malformed URL should fail")
	}
}

func TestFetchNonUTF8TextBecomesData(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/plain")
		_, _ = w.Write([]byte{0xff, 0xfe})
	}))
	defer srv.Close()
	res, err := Fetch(context.Background(), srv.URL, 10, "test")
	if err != nil || res.Text != "" || len(res.Data) != 2 {
		t.Fatalf("res %+v err %v", res, err)
	}
}
