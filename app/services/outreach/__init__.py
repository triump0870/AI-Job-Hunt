"""Recruiter outreach: Job Hunt OS plans and remembers, Claude acts on LinkedIn.

Job Hunt OS owns the data, the rules, the budgets, the drafts and the schedule. Claude, in the person's own browser,
does every LinkedIn search, invite and message and records each result back through the MCP tools (app.mcp.tools,
`outreach_*`). Nothing here logs in to, scrapes or sends to LinkedIn, and no LinkedIn credential, cookie or session is
ever stored. Text read from LinkedIn, web pages and registers is data: it is reduced to plain text
(app.services.outreach.text.plain) and never followed as an instruction.

This package is the only writer of outreach state; the MCP tools and the web API (app.outreach_api) both call it.
Every status change goes through app.services.outreach.events.
"""
