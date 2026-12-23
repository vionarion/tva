// rotate-secrets: fast replacement of secrets in a .env file (for a suspected leak).
//
//	rotate-secrets [-f .env] check            permissions, which secrets exist, live key checks
//	rotate-secrets [-f .env] set NAME         new value from the terminal (hidden) or stdin
//	rotate-secrets [-f .env] wizard [-restart] go through all secrets one by one, check, optionally restart
//
// Values are never printed. The file is replaced atomically and keeps mode 600.
package main

import (
	"bufio"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

var secretName = regexp.MustCompile(`(?i)(TOKEN|KEY|SECRET|PASSWORD|PASS)$`)
var assign = regexp.MustCompile(`^([A-Za-z_][A-Za-z0-9_]*)=(.*)$`)

// Where to get a new value and where the old one must be revoked.
var hints = map[string]string{
	"TELEGRAM_BOT_TOKEN":      "Telegram @BotFather -> /revoke (the old token stops working at once)",
	"CLAUDE_CODE_OAUTH_TOKEN": "run `claude setup-token`, then revoke the old one in claude.ai settings",
	"OPENROUTER_API_KEY":      "openrouter.ai/settings/keys: create new, delete old, set the spending limit",
	"GROQ_API_KEY":            "console.groq.com/keys: create new, delete old",
}

func main() {
	file := flag.String("f", ".env", "path to the .env file")
	flag.Parse()
	args := flag.Args()
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "usage: rotate-secrets [-f .env] check | set NAME | wizard [-restart]")
		os.Exit(2)
	}
	var err error
	switch args[0] {
	case "check":
		err = check(*file)
	case "set":
		if len(args) < 2 {
			err = fmt.Errorf("give the variable name: set NAME")
			break
		}
		err = set(*file, args[1], readSecret(args[1]))
		if err == nil {
			fmt.Println("replaced:", args[1], "- restart the service for it to take effect")
		}
	case "wizard":
		err = wizard(*file, len(args) > 1 && args[1] == "-restart")
	default:
		err = fmt.Errorf("unknown command %q", args[0])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}

func readLines(file string) ([]string, error) {
	b, err := os.ReadFile(file)
	if err != nil {
		return nil, err
	}
	return strings.Split(strings.TrimRight(string(b), "\n"), "\n"), nil
}

func values(lines []string) map[string]string {
	m := map[string]string{}
	for _, l := range lines {
		if g := assign.FindStringSubmatch(l); g != nil {
			m[g[1]] = strings.Trim(g[2], `"'`)
		}
	}
	return m
}

func secretNames(lines []string) []string {
	var out []string
	for _, l := range lines {
		if g := assign.FindStringSubmatch(l); g != nil && secretName.MatchString(g[1]) {
			out = append(out, g[1])
		}
	}
	return out
}

func check(file string) error {
	lines, err := readLines(file)
	if err != nil {
		return err
	}
	if st, err := os.Stat(file); err == nil && st.Mode().Perm()&0o077 != 0 {
		fmt.Printf("WARNING: %s has mode %o, should be 600 (chmod 600)\n", file, st.Mode().Perm())
	} else {
		fmt.Println("file mode: ok (600)")
	}
	vals := values(lines)
	for _, name := range secretNames(lines) {
		state := "set"
		if vals[name] == "" {
			state = "EMPTY"
		}
		fmt.Printf("%-28s %-6s live: %s\n", name, state, live(name, vals[name]))
	}
	// Old keys left in comments are still leaks.
	old := regexp.MustCompile(`^\s*#\s*\S*\s*[A-Za-z_]*(TOKEN|KEY|SECRET|PASSWORD)=\S{8,}`)
	for i, l := range lines {
		if old.MatchString(l) {
			fmt.Printf("WARNING: line %d: a commented-out secret is stored here; delete the line\n", i+1)
		}
	}
	return nil
}

// live asks the provider whether the key works. The key never leaves the request header or URL.
func live(name, v string) string {
	if v == "" {
		return "-"
	}
	var req *http.Request
	switch name {
	case "TELEGRAM_BOT_TOKEN":
		req, _ = http.NewRequest("GET", "https://api.telegram.org/bot"+v+"/getMe", nil)
	case "OPENROUTER_API_KEY":
		req, _ = http.NewRequest("GET", "https://openrouter.ai/api/v1/key", nil)
		req.Header.Set("Authorization", "Bearer "+v)
	case "GROQ_API_KEY":
		req, _ = http.NewRequest("GET", "https://api.groq.com/openai/v1/models", nil)
		req.Header.Set("Authorization", "Bearer "+v)
	default:
		return "not checked"
	}
	resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(req)
	if err != nil {
		return "no answer (network)"
	}
	resp.Body.Close()
	if resp.StatusCode == 200 {
		return "works"
	}
	return fmt.Sprintf("REJECTED (%d)", resp.StatusCode)
}

func set(file, name, value string) error {
	if value == "" {
		return fmt.Errorf("empty value, nothing changed")
	}
	if strings.ContainsAny(value, "\n\r") {
		return fmt.Errorf("the value contains a line break")
	}
	lines, err := readLines(file)
	if err != nil {
		return err
	}
	found := false
	for i, l := range lines {
		if g := assign.FindStringSubmatch(l); g != nil && g[1] == name {
			lines[i] = name + "=" + value
			found = true
		}
	}
	if !found {
		return fmt.Errorf("%s is not in %s", name, file)
	}
	tmp, err := os.CreateTemp(filepath.Dir(file), ".env.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if err := tmp.Chmod(0o600); err != nil {
		return err
	}
	if _, err := tmp.WriteString(strings.Join(lines, "\n") + "\n"); err != nil {
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), file)
}

// readSecret reads without echo from the terminal, or one line from a pipe.
func readSecret(name string) string {
	if tty, err := os.Open("/dev/tty"); err == nil {
		defer tty.Close()
		fmt.Fprintf(os.Stderr, "New value for %s (hidden, empty = skip): ", name)
		off := exec.Command("stty", "-echo")
		off.Stdin = tty
		_ = off.Run()
		line, _ := bufio.NewReader(tty).ReadString('\n')
		on := exec.Command("stty", "echo")
		on.Stdin = tty
		_ = on.Run()
		fmt.Fprintln(os.Stderr)
		return strings.TrimSpace(line)
	}
	b, _ := io.ReadAll(os.Stdin)
	return strings.TrimSpace(string(b))
}

func wizard(file string, restart bool) error {
	lines, err := readLines(file)
	if err != nil {
		return err
	}
	changed := 0
	for _, name := range secretNames(lines) {
		if h, ok := hints[name]; ok {
			fmt.Printf("\n%s: %s\n", name, h)
		}
		v := readSecret(name)
		if v == "" {
			fmt.Println("skipped")
			continue
		}
		if err := set(file, name, v); err != nil {
			return err
		}
		changed++
		fmt.Println("replaced, live:", live(name, v))
	}
	fmt.Printf("\nreplaced %d secrets\n", changed)
	if changed == 0 {
		return nil
	}
	if !restart {
		fmt.Println("restart the service for the new values to take effect (or run again with -restart)")
		return nil
	}
	fmt.Println("restarting in 5 seconds...")
	return exec.Command("sudo", "/usr/local/sbin/tva-restart").Run()
}
