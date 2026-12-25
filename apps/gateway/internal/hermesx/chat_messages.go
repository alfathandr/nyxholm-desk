package hermesx

import (
	"encoding/json"
	"strings"
)

const maxChatMessages = 100

func validChatMessages(messages []json.RawMessage) bool {
	if len(messages) == 0 || len(messages) > maxChatMessages {
		return false
	}
	for _, raw := range messages {
		var message struct {
			Role    string
			Content json.RawMessage
		}
		if json.Unmarshal(raw, &message) != nil || !validChatContent(message.Role, message.Content) {
			return false
		}
	}
	return true
}

func validChatContent(role string, content json.RawMessage) bool {
	if role != "system" && role != "user" && role != "assistant" {
		return false
	}
	var text *string
	if json.Unmarshal(content, &text) == nil && text != nil {
		return role == "assistant" || strings.TrimSpace(*text) != ""
	}
	if role != "user" {
		return false
	}
	var parts []struct {
		Type     string  `json:"type"`
		Text     *string `json:"text"`
		ImageURL struct {
			URL string `json:"url"`
		} `json:"image_url"`
	}
	if json.Unmarshal(content, &parts) != nil || len(parts) == 0 {
		return false
	}
	for _, part := range parts {
		switch part.Type {
		case "text":
			if part.Text == nil {
				return false
			}
		case "image_url":
			if strings.TrimSpace(part.ImageURL.URL) == "" {
				return false
			}
		default:
			return false
		}
	}
	return true
}
