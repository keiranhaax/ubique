package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"strings"
)

// Config is the agent's config.json.
type Config struct {
	DeviceID       string   `json:"device_id"`
	Listen         string   `json:"listen"`
	AllowedSources []string `json:"allowed_sources"`
	TokenFile      string   `json:"token_file"`
	PolicyFile     string   `json:"policy_file"`
	StateDir       string   `json:"state_dir"`
	Shell          string   `json:"shell,omitempty"`
	RipgrepPath    string   `json:"rg_path,omitempty"`
	MaxWaitMs      int      `json:"max_wait_ms,omitempty"`
}

// LoadConfig reads and validates a config file. Unknown keys are an error.
func LoadConfig(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, err
	}
	var c Config
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&c); err != nil {
		return Config{}, fmt.Errorf("parse %s: %w", path, err)
	}
	err = c.validate()
	return c, err
}

func (c *Config) validate() error {
	var missing []string
	required := map[string]string{"device_id": c.DeviceID, "listen": c.Listen, "token_file": c.TokenFile, "state_dir": c.StateDir}
	for name, v := range required {
		if v == "" {
			missing = append(missing, name)
		}
	}
	if len(c.AllowedSources) == 0 {
		missing = append(missing, "allowed_sources")
	}
	if len(missing) > 0 {
		sort.Strings(missing)
		return fmt.Errorf("config is missing %s", strings.Join(missing, ", "))
	}
	if c.MaxWaitMs <= 0 {
		c.MaxWaitMs = 60000
	}
	return nil
}
