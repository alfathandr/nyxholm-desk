package hermesx

import (
	"fmt"
	"regexp"
	"strings"
)

var artifactBlock = regexp.MustCompile(`(?is)<hermes-artifact\b([^>]*)>(.*?)</hermes-artifact>`)
var artifactAttribute = regexp.MustCompile(`([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')`)
var artifactSlugSpace = regexp.MustCompile(`[^a-z0-9]+`)

func completedRunArtifacts(message StoredMessage) []Artifact {
	var out []Artifact
	for i, block := range artifactBlock.FindAllStringSubmatch(message.Content, -1) {
		body := strings.TrimSuffix(strings.TrimSuffix(strings.TrimPrefix(strings.TrimPrefix(block[2], "\r\n"), "\n"), "\n"), "\r")
		if strings.TrimSpace(body) == "" {
			continue
		}
		attrs := map[string]string{}
		for _, attr := range artifactAttribute.FindAllStringSubmatch(block[1], -1) {
			attrs[strings.ToLower(attr[1])] = strings.TrimSpace(attr[2] + attr[3])
		}
		id := strAttr(attrs, "identifier", "id")
		title := strAttr(attrs, "title", "identifier")
		if title == "" {
			title = fmt.Sprintf("Artifact %d", i+1)
		}
		if id == "" {
			id = strings.Trim(artifactSlugSpace.ReplaceAllString(strings.ToLower(title), "-"), "-")
			if id == "" {
				id = fmt.Sprintf("artifact-%d", i+1)
			}
		}
		kind := strings.ToLower(strAttr(attrs, "type", "kind"))
		switch kind {
		case "", "md":
			kind = "markdown"
		case "text/html":
			kind = "html"
		case "image/svg+xml":
			kind = "svg"
		case "application/json":
			kind = "json"
		case "text/csv":
			kind = "csv"
		}
		out = append(out, Artifact{MessageID: message.ID, Identifier: id, Title: title, Kind: kind, Language: strAttr(attrs, "language", "lang"), Content: body})
	}
	return out
}

func strAttr(attrs map[string]string, keys ...string) string {
	for _, k := range keys {
		if attrs[k] != "" {
			return attrs[k]
		}
	}
	return ""
}
