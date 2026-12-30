// qq_gotest: the go-module adapter's helper (recipes). Standard library only.
//
//	go run qq_gotest.go -version WANT          exit 1 unless this Go is exactly WANT (1.27.5)
//	go run qq_gotest.go JUNIT [PACKAGES...]    go test -json PACKAGES, written to JUNIT as JUnit XML
//
// The test mode runs the `go` on PATH (the pinned toolchain comes first there), prints the test
// output as it arrives, writes one JUnit case per test (and one per package that fails without a
// failing test, such as a build error), and exits with go test's exit code.
package main

import (
	"bufio"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
)

type event struct {
	Action      string
	Package     string
	Test        string
	Elapsed     float64
	Output      string
	ImportPath  string // build-output events: the package being built
	FailedBuild string // a package's fail event: the package whose build failed
}

type failure struct {
	Message string `xml:"message,attr"`
	Text    string `xml:",chardata"`
}

type skipped struct {
	Message string `xml:"message,attr"`
}

type testcase struct {
	Classname string   `xml:"classname,attr"`
	Name      string   `xml:"name,attr"`
	Time      string   `xml:"time,attr"`
	Failure   *failure `xml:"failure,omitempty"`
	Skipped   *skipped `xml:"skipped,omitempty"`
}

type testsuite struct {
	XMLName  xml.Name   `xml:"testsuite"`
	Name     string     `xml:"name,attr"`
	Tests    int        `xml:"tests,attr"`
	Failures int        `xml:"failures,attr"`
	Skipped  int        `xml:"skipped,attr"`
	Cases    []testcase `xml:"testcase"`
}

const maxOutput = 8000

func tail(s string) string {
	if len(s) > maxOutput {
		return s[len(s)-maxOutput:]
	}
	return s
}

func checkVersion(want string) int {
	got := strings.TrimPrefix(runtime.Version(), "go")
	if got == want {
		return 0
	}
	fmt.Fprintf(os.Stderr, "pinned Go %s, found %s\n", want, got)
	return 1
}

func main() {
	if len(os.Args) == 3 && os.Args[1] == "-version" {
		os.Exit(checkVersion(os.Args[2]))
	}
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: qq_gotest -version WANT | qq_gotest JUNIT [PACKAGES...]")
		os.Exit(2)
	}
	junit, pkgs := os.Args[1], os.Args[2:]
	if len(pkgs) == 0 {
		pkgs = []string{"./..."}
	}
	cmd := exec.Command("go", append([]string{"test", "-json"}, pkgs...)...)
	cmd.Stderr = os.Stderr
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		fmt.Fprintln(os.Stderr, "qq:", err)
		os.Exit(127)
	}
	if err := cmd.Start(); err != nil {
		fmt.Fprintln(os.Stderr, "qq: could not start go test:", err)
		os.Exit(127)
	}
	outputs := map[string]*strings.Builder{} // package or package/test -> output
	results := map[string]event{}            // package/test -> its final event
	pkgResult := map[string]event{}
	buildOut := map[string]*strings.Builder{} // import path -> its compiler output
	var order []string
	scanner := bufio.NewScanner(stdout)
	scanner.Buffer(make([]byte, 1<<20), 16<<20)
	for scanner.Scan() {
		line := scanner.Bytes()
		var ev event
		if json.Unmarshal(line, &ev) != nil || ev.Action == "" {
			fmt.Println(string(line)) // not an event: build output and the like
			continue
		}
		key := ev.Package
		if ev.Test != "" {
			key += "\x00" + ev.Test
		}
		switch ev.Action {
		case "output":
			fmt.Print(ev.Output)
			b, ok := outputs[key]
			if !ok {
				b = &strings.Builder{}
				outputs[key] = b
			}
			if b.Len() < 4*maxOutput {
				b.WriteString(ev.Output)
			}
		case "build-output":
			// Compiler errors arrive as these events (Go 1.24 and later), not as plain lines.
			fmt.Print(ev.Output)
			b, ok := buildOut[ev.ImportPath]
			if !ok {
				b = &strings.Builder{}
				buildOut[ev.ImportPath] = b
			}
			if b.Len() < 4*maxOutput {
				b.WriteString(ev.Output)
			}
		case "pass", "fail", "skip":
			if ev.Test == "" {
				pkgResult[ev.Package] = ev
			} else {
				if _, seen := results[key]; !seen {
					order = append(order, key)
				}
				results[key] = ev
			}
		}
	}
	waitErr := cmd.Wait()
	code := 0
	if waitErr != nil {
		code = 1
		if ee, ok := waitErr.(*exec.ExitError); ok {
			code = ee.ExitCode()
		}
	}
	suite := testsuite{Name: "go test"}
	failedPkgs := map[string]bool{}
	for _, key := range order {
		ev := results[key]
		tc := testcase{Classname: ev.Package, Name: ev.Test, Time: fmt.Sprintf("%.3f", ev.Elapsed)}
		out := ""
		if b := outputs[key]; b != nil {
			out = b.String()
		}
		switch ev.Action {
		case "fail":
			tc.Failure = &failure{Message: "FAIL", Text: tail(out)}
			suite.Failures++
			failedPkgs[ev.Package] = true
		case "skip":
			tc.Skipped = &skipped{Message: "skipped"}
			suite.Skipped++
		}
		suite.Cases = append(suite.Cases, tc)
	}
	var pkgNames []string
	for name := range pkgResult {
		pkgNames = append(pkgNames, name)
	}
	sort.Strings(pkgNames)
	for _, name := range pkgNames {
		ev := pkgResult[name]
		if ev.Action == "fail" && !failedPkgs[name] {
			out := ""
			if b := buildOut[ev.FailedBuild]; ev.FailedBuild != "" && b != nil {
				out = b.String()
			}
			if b := outputs[name]; b != nil {
				out += b.String()
			}
			suite.Cases = append(suite.Cases, testcase{Classname: name, Name: "(package)",
				Time: fmt.Sprintf("%.3f", ev.Elapsed), Failure: &failure{Message: "package failed", Text: tail(out)}})
			suite.Failures++
		}
	}
	if code != 0 && suite.Failures == 0 {
		suite.Cases = append(suite.Cases, testcase{Classname: "go test", Name: "go test",
			Failure: &failure{Message: fmt.Sprintf("go test exited %d", code)}})
		suite.Failures++
	}
	suite.Tests = len(suite.Cases)
	data, err := xml.MarshalIndent(suite, "", "  ")
	if err == nil {
		if err = os.MkdirAll(filepath.Dir(junit), 0o755); err == nil {
			err = os.WriteFile(junit, append([]byte(xml.Header), append(data, '\n')...), 0o644)
		}
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "qq: could not write", junit+":", err)
		if code == 0 {
			code = 1
		}
	}
	os.Exit(code)
}
