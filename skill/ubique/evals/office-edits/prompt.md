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

On the server, in /home/alice/ubique-skill-eval/office-edits/work: 1) in settings.yaml raise the sync retry_limit to 8 (leave the upload one alone); 2) in budget.xlsx, sheet Q4, set Marketing for November to 4200 and add a Travel line with 300, 250 and 400 for Oct to Dec; 3) make summary.pdf in the same folder with the title "Q4 budget update" and a table of the Q4 lines with the new numbers and each line's total.
