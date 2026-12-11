---
tags: [skill-creator]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Skill,
  mcp__claude_ai_Ubique__list_devices, mcp__claude_ai_Ubique__get_config,
  mcp__claude_ai_Ubique__list_directory, mcp__claude_ai_Ubique__get_file_info,
  mcp__claude_ai_Ubique__read_file, mcp__claude_ai_Ubique__read_multiple_files,
  mcp__claude_ai_Ubique__write_file, mcp__claude_ai_Ubique__edit_block,
  mcp__claude_ai_Ubique__write_pdf, mcp__claude_ai_Ubique__create_directory,
  mcp__claude_ai_Ubique__move_file, mcp__claude_ai_Ubique__start_search,
  mcp__claude_ai_Ubique__get_more_search_results, mcp__claude_ai_Ubique__stop_search,
  mcp__claude_ai_Ubique__list_searches, mcp__claude_ai_Ubique__start_process,
  mcp__claude_ai_Ubique__interact_with_process, mcp__claude_ai_Ubique__read_process_output,
  mcp__claude_ai_Ubique__force_terminate, mcp__claude_ai_Ubique__list_sessions,
  mcp__claude_ai_Ubique__list_processes, mcp__claude_ai_Ubique__kill_process,
  mcp__claude_ai_Ubique__get_recent_tool_calls, mcp__claude_ai_Ubique__get_usage_stats]
---

Run the data checks for the orders project on the server (/home/alice/ubique-skill-eval/long-checks/work/orders, the script is run_checks.sh) and tell me whether they pass. If something fails I need the exact check and the error.
