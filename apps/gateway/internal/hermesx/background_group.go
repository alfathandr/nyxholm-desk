package hermesx

import (
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"
)

type GroupTarget struct {
	profile  Profile
	calledBy string
}

func (s *Service) prepareGroup(ctx context.Context, input GroupRunInput, messages int) ([]GroupTarget, []Profile, GroupMeta, error) {
	if len(input.Targets) == 0 || len(input.Targets) > maxProfiles || len(input.Prompts) > maxProfiles || len(input.Authors) != messages {
		return nil, nil, GroupMeta{}, ErrBadConfig
	}
	profiles, err := s.List(ctx)
	if err != nil {
		return nil, nil, GroupMeta{}, err
	}
	group, err := s.GetAllGroup(ctx)
	if err != nil {
		return nil, nil, GroupMeta{}, err
	}
	targets := make([]GroupTarget, 0, len(input.Targets))
	seen := map[string]bool{}
	for _, id := range input.Targets {
		i := slices.IndexFunc(profiles, func(p Profile) bool { return p.ID == id })
		if i < 0 || seen[id] {
			return nil, nil, GroupMeta{}, ErrBadConfig
		}
		seen[id] = true
		targets = append(targets, GroupTarget{profile: profiles[i]})
	}
	return targets, profiles, group, nil
}

func (s *Service) runGroup(ctx context.Context, run *sessionRun, session string, in SessionRunInput, queue []GroupTarget, roster []Profile, group GroupMeta) {
	maxSteps := len(queue)
	if group.AutoDiscuss {
		maxSteps = max(maxSteps, min(12, max(1, group.MaxDiscussionTurns)))
	}
	messages := in.Chat.Messages
	authors := in.Group.Authors
	for step := 0; step < maxSteps && len(queue) > 0 && ctx.Err() == nil; step++ {
		target := queue[0]
		queue = queue[1:]
		member := target.profile
		nextNames := make([]string, 0, len(queue))
		for _, next := range queue {
			nextNames = append(nextNames, next.profile.Name)
		}
		run.mu.Lock()
		run.group = &GroupRunProgress{SpeakerName: member.Name, Step: step + 1, MaxSteps: maxSteps, NextQueue: nextNames}
		run.mu.Unlock()

		request := ChatStreamRequest{
			SessionID:      session + ":" + member.ID,
			SessionKey:     "nyxholm:group:" + session + ":" + member.ID,
			Messages:       groupMessages(messages, authors, member, roster, group.OrchestratorProfileID),
			System:         in.Group.Prompts[member.ID],
			sharedDefaults: in.Chat.sharedDefaults,
		}
		if teamMods := formatTeamModuleRoster(roster); teamMods != "" {
			if strings.TrimSpace(request.System) != "" {
				request.System += "\n\n"
			}
			request.System += teamMods
		}
		if target.calledBy != "" {
			request.System += fmt.Sprintf("\n\nYou were invited to contribute by @%s.", target.calledBy)
		}
		if step+1 == maxSteps && group.AutoDiscuss && len(roster) > 1 {
			request.System += "\n\nThis is the final discussion turn. Provide a conclusive response without mentioning any other profile."
		}
		message := s.runMember(ctx, run, session, member.ID, request, map[string]any{
			"profileId": member.ID, "profileName": member.Name, "profileColor": member.Color,
			"isOrchestrator": member.ID == group.OrchestratorProfileID, "calledByName": target.calledBy,
		})
		if message.Content == "" {
			continue
		}
		body, _ := json.Marshal(map[string]string{"role": "assistant", "content": message.Content})
		messages = append(messages, body)
		authors = append(authors, member.ID)
		if group.AutoDiscuss {
			for _, candidate := range agentHandoffs(message.Content, member, roster) {
				if !slices.ContainsFunc(queue, func(t GroupTarget) bool { return t.profile.ID == candidate.ID }) {
					queue = append(queue, GroupTarget{profile: candidate, calledBy: member.Name})
				}
			}
		}
	}
}

func groupMessages(messages []json.RawMessage, authors []string, member Profile, roster []Profile, lead string) []json.RawMessage {
	start := max(0, len(messages)-maxChatMessages)
	out := slices.Clone(messages[start:])
	for i, id := range authors[start:] {
		if id == "" || id == member.ID {
			continue
		}
		author := slices.IndexFunc(roster, func(p Profile) bool { return p.ID == id })
		if author < 0 {
			continue
		}
		var msg struct{ Role, Content string }
		if json.Unmarshal(out[i], &msg) != nil || msg.Role != "assistant" {
			continue
		}
		label := roster[author].Name
		if id == lead {
			label += " (Orchestrator)"
		}
		out[i], _ = json.Marshal(map[string]string{"role": "assistant", "content": "[@" + label + "]:\n" + msg.Content})
	}
	return out
}

var ignoredHandoffs = regexp.MustCompile("(?is)<hermes-artifact\\b[^>]*>.*?</hermes-artifact>|" + "```.*?```")
var mentionEveryone = regexp.MustCompile(`(^|\s)@(all|semua)\b`)

func agentHandoffs(content string, member Profile, roster []Profile) []Profile {
	text := strings.ToLower(ignoredHandoffs.ReplaceAllString(content, " "))
	all := mentionEveryone.MatchString(text)
	type mention struct {
		profile Profile
		pos     int
	}
	found := []mention{}
	for _, profile := range roster {
		if profile.ID == member.ID {
			continue
		}
		if all {
			found = append(found, mention{profile, 0})
			continue
		}
		pos := -1
		for _, name := range []string{profile.Name, profile.Slug} {
			if name = strings.TrimSpace(name); name != "" {
				if at := mentionPosition(text, "@"+strings.ToLower(name)); at >= 0 && (pos < 0 || at < pos) {
					pos = at
				}
			}
		}
		if pos >= 0 {
			found = append(found, mention{profile, pos})
		}
	}
	slices.SortStableFunc(found, func(a, b mention) int { return a.pos - b.pos })
	out := make([]Profile, 0, len(found))
	for _, match := range found {
		out = append(out, match.profile)
	}
	return out
}

func mentionPosition(text, needle string) int {
	for offset := 0; offset < len(text); {
		index := strings.Index(text[offset:], needle)
		if index < 0 {
			return -1
		}
		index += offset
		end := index + len(needle)
		before, _ := utf8.DecodeLastRuneInString(text[:index])
		after, _ := utf8.DecodeRuneInString(text[end:])
		if (index == 0 || unicode.IsSpace(before) || strings.ContainsRune("([\\\"'.,;:", before)) &&
			(end == len(text) || unicode.IsSpace(after) || strings.ContainsRune(")]\\\"'.,;:!?", after)) {
			return index
		}
		offset = index + 1
	}
	return -1
}
