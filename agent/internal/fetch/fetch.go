// Package fetch downloads a URL for read_file with isUrl, on the device itself.
package fetch

import (
	"context"
	"errors"
	"fmt"
	"io"
	"mime"
	"net/http"
	"net/url"
	"strings"
	"unicode/utf8"
)

// Result is a fetched URL. Text is set for textual UTF-8 bodies, Data otherwise.
type Result struct {
	URL         string `json:"url"`
	FinalURL    string `json:"finalUrl"`
	Status      int    `json:"status"`
	ContentType string `json:"contentType"`
	Text        string `json:"text,omitempty"`
	Data        []byte `json:"data,omitempty"`
	Size        int    `json:"size"`
	Truncated   bool   `json:"truncated"`
}

// Fetch GETs an http or https URL, keeping at most maxBytes of the body.
func Fetch(ctx context.Context, rawURL string, maxBytes int64, userAgent string) (Result, error) {
	u, err := parseHTTPURL(rawURL)
	if err != nil {
		return Result{}, err
	}
	resp, err := get(ctx, u, userAgent)
	if err != nil {
		return Result{}, err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if err != nil {
		return Result{}, err
	}
	return toResult(rawURL, resp, body, maxBytes), nil
}

func parseHTTPURL(rawURL string) (*url.URL, error) {
	u, err := url.Parse(rawURL)
	if err != nil {
		return nil, err
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return nil, fmt.Errorf("unsupported URL scheme %q", u.Scheme)
	}
	return u, nil
}

func get(ctx context.Context, u *url.URL, userAgent string) (*http.Response, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u.String(), nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", userAgent)
	client := &http.Client{CheckRedirect: func(_ *http.Request, via []*http.Request) error {
		if len(via) >= 5 {
			return errors.New("too many redirects")
		}
		return nil
	}}
	return client.Do(req)
}

func toResult(rawURL string, resp *http.Response, body []byte, maxBytes int64) Result {
	res := Result{URL: rawURL, FinalURL: resp.Request.URL.String(), Status: resp.StatusCode, ContentType: resp.Header.Get("Content-Type")}
	if int64(len(body)) > maxBytes {
		body, res.Truncated = body[:maxBytes], true
	}
	res.Size = len(body)
	if isTextual(res.ContentType) && utf8.Valid(body) {
		res.Text = string(body)
	} else {
		res.Data = body
	}
	return res
}

func isTextual(contentType string) bool {
	mt, _, err := mime.ParseMediaType(contentType)
	if err != nil {
		return false
	}
	if strings.HasPrefix(mt, "text/") || strings.HasSuffix(mt, "+json") || strings.HasSuffix(mt, "+xml") {
		return true
	}
	switch mt {
	case "application/json", "application/xml", "application/javascript", "application/x-javascript":
		return true
	}
	return false
}
