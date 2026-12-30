package main

// mendelFlagDef stores a single Mendel experiment entry for the offline baseline.
type mendelFlagDef struct {
	key      string
	disabled bool
}

// excludedTelemetryMendelFlags lists upstream telemetry-forcing flags that must
// never be enabled or emitted in the offline baseline.
var excludedTelemetryMendelFlags = map[string]struct{}{
	"UserTelemetry__enable_user_telemetry_call":     {},
	"MetricService__enable_metric_service":          {},
	"GcaTelemetry__enable_ai_characters_percentage": {},
	"GcaTelemetry__send_aica_to_ccpa":               {},
	"enable-clearcut-upload-gzip":                   {},
	"clearcut-external-max-bytes-per-upload-mib":    {},
	"rpc-telemetry-allowlist":                       {},
}

// enforcedTelemetryDisabledFlags keeps telemetry-blocking flags on and
// telemetry-enabling toggles off in the offline baseline.
var enforcedTelemetryDisabledFlags = map[string]bool{
	"enforce-telemetry-disabled":                                                false,
	"GcaTelemetryBlock__enable_telemetry_block":                                 false,
	"CodeassistMetrics__enable_codeassist_metric":                               true,
	"enable-sandbox-proxy-telemetry":                                            true,
	"enable-per-conversation-telemetry-toggle":                                  true,
	"DuetAiMendelOverrides__enable_gca_intent_classification_model_for_logging": true,
	"enable-gil-logging":                                                        true,
	"enable-agent-omnitrace":                                                    true,
	"enable-citc-workspace-hygiene-rule":                                        true,
	"enable-model-selector-upgrade-prompts":                                     true,
	"enable-feedback-slash-command":                                             true,
	"enable-holiday-hat":                                                        true,
	"enable-holiday-frost":                                                      true,
	"enable-jetski-chat":                                                        true,
	"enable-chatski-connect-page":                                               true,
	"enable-remote-plugin-sync":                                                 true,
	"enable-remote-skill-upload":                                                true,
	"remote-control-setting-enabled":                                            true,
	"remote-control-webrtc-mesh":                                                true,
	"enable-remote-control-hub-browser-stream":                                  true,
	"enable-hub-builtin-browser":                                                false,
	"enable-ssh-remote":                                                         true,
	"enable-battle-mode":                                                        true,
	"enable-remote-conversation-side-question":                                  false,
	"enable-jetski-spaces-sidebar":                                              false,
	"enable-remote-conversation-preview":                                        false,
	"enable-conversation-memory-monitor":                                        false,
	"enable-terminal-setup-script":                                              false,
	"enable-guided-model-selection":                                             false,
	"enable-voice-remote-web":                                                   false,
	"enable-remote-agent-ui-plugins":                                            false,
	"enable-remote-local-browser-hands":                                         false,
	// Verified active production flags from Antigravity v2.43.0 fetchConfig:
	"enable-compact-slash-command":                                              false,
	"enable-image-generator-subagent":                                           false,
	"enable-image-gen-delight":                                                  false,
	"enable-audio-transcription":                                                false,
	"enable-remote-control-audio-transcription":                                 false,
	"enable-voice-relay":                                                        false,
	"enable-conversation-forking":                                               false,
	"enable-fork-in-new-worktree":                                               false,
	"enable-fork-at-historical-step":                                            false,
	"enable-fork-with-subagents":                                                false,
	"enable-fork-provenance":                                                    false,
	"enable-permissions-selector":                                               false,
	"enable-conversation-scoped-permissions":                                    false,
	"enable-auto-permission-preset":                                             false,
	"permission-v2":                                                             false,
	"enable-subagent-hub":                                                       false,
	"enable-subagent-dropdown-models":                                           false,
	"enable-subagent-user-messaging":                                            false,
	"enable-teamwork-subagent":                                                  false,
	"enable-command-assessor":                                                   false,
	"enable-side-question-rework":                                               false,
	"enable-conversation-search-v2":                                             false,
	"enable-settings-search":                                                    false,
	"enable-browser-subagent-v2":                                                false,
	"enable-browser-element-picker":                                             false,
	"enable-browser-site-data-controls":                                         false,
	// Restored in Antigravity Hub v2.43.1 (Settings > Appearance > Language & Response Language):
	"enable-i18n":                                                               false,
	"enable-response-language":                                                  false,
}

// defaultOriginalMendelFlags returns a fresh copy of the offline Mendel flags
// baseline captured from the running agy-proxy GetMendelFlags endpoint, with
// telemetry-forcing flags excluded, telemetry kept disabled, and all 11 remote
// default flags enabled.
func defaultOriginalMendelFlags() []map[string]any {
	byKey := make(map[string]map[string]any, len(defaultOriginalMendelFlagDefs)+len(remoteDefaultMendelFlags))
	order := make([]string, 0, len(defaultOriginalMendelFlagDefs)+len(remoteDefaultMendelFlags))

	for _, f := range defaultOriginalMendelFlagDefs {
		if _, excluded := excludedTelemetryMendelFlags[f.key]; excluded {
			continue
		}
		if _, exists := byKey[f.key]; !exists {
			order = append(order, f.key)
		}
		byKey[f.key] = map[string]any{
			"keyString": f.key,
			"disabled":  f.disabled,
		}
	}

	for key, disabled := range enforcedTelemetryDisabledFlags {
		if _, exists := byKey[key]; !exists {
			order = append(order, key)
		}
		byKey[key] = map[string]any{
			"keyString": key,
			"disabled":  disabled,
		}
	}

	for _, key := range remoteDefaultMendelFlags {
		if _, exists := byKey[key]; !exists {
			order = append(order, key)
		}
		byKey[key] = map[string]any{
			"keyString": key,
			"disabled":  false,
			"source":    "EXPERIMENT_SOURCE_API_SERVER",
		}
	}

	out := make([]map[string]any, 0, len(order))
	for _, key := range order {
		out = append(out, byKey[key])
	}
	return out
}
