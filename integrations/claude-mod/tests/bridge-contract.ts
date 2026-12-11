export default {
  "about": [
    "The calls the Claude Code mod (hooks/index.ts) makes to the Bridge, and what the Bridge answers.",
    "Both test suites use this one file. hooks/bridge.test.ts imports it, checks that the mod sends exactly these",
    "requests (actor mod) and feeds it these responses; tests/test_claude_mod_contract.py reads the JSON after",
    "`export default`, plays every scene against a real Bridge app (frozen clock, counted message ids) and checks",
    "that it answers exactly these responses. A change on either side that the other does not follow turns one of",
    "the two suites red.",
    "Requests are written by hand. Responses are recorded: AGENT_BRIDGE_WRITE_CONTRACT=1 python -m pytest",
    "tests/test_claude_mod_contract.py, then read the diff.",
    "actor setup: a call another party makes (a sender, the target session); actor clock: time passes.",
    "Keep it JSON: everything after `export default ` must parse as one JSON document."
  ],
  "scenes": {
    "self_inject_idle": [
      {
        "name": "the sender registers",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {},
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "register",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "claude-app",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "derived": true,
            "fresh": true
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "claude-app",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "a message is sent",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "agy-lead",
            "to": "claude-app",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ]
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-app",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-app",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "wait",
        "actor": "mod",
        "request": {
          "method": "GET",
          "path": "/api/peers/claude-app/wait",
          "query": {
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "timeout": "25",
            "relay": "1"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "messages",
            "messages": [
              {
                "id": "msg_000000000001",
                "client_msg_id": null,
                "from": "agy-lead",
                "to": "claude-app",
                "reply_to": null,
                "priority": "normal",
                "summary": "please check the schema",
                "body": "please check the schema",
                "refs": [
                  "docs/a.md",
                  "docs/b.md"
                ],
                "created_at": "2026-11-29T08:00:00Z",
                "deliveries": [
                  {
                    "peer": "claude-app",
                    "state": "delivered",
                    "delivered_at": "2026-11-29T08:00:00Z",
                    "acked_at": null,
                    "attempts": 1,
                    "lease_until": "2026-11-29T08:05:00Z",
                    "claimed_by": "5e5e5e5e-0000-4000-8000-000000000001",
                    "last_error": null,
                    "dead_at": null,
                    "not_before": null
                  }
                ],
                "attempts": 1,
                "lease_until": "2026-11-29T08:05:00Z"
              }
            ]
          }
        }
      },
      {
        "name": "ack",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages/msg_000000000001/ack",
          "body": {
            "peer": "claude-app"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-app",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-app",
                "state": "acked",
                "delivered_at": "2026-11-29T08:00:00Z",
                "acked_at": "2026-11-29T08:00:00Z",
                "attempts": 1,
                "lease_until": null,
                "claimed_by": "5e5e5e5e-0000-4000-8000-000000000001",
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "peers",
        "actor": "mod",
        "request": {
          "method": "GET",
          "path": "/api/peers"
        },
        "response": {
          "status": 200,
          "body": {
            "peers": [
              {
                "peer": "agy-lead",
                "runtime": "antigravity",
                "handle": "conv-agy",
                "workspace": "/workspace/agy",
                "status": "idle",
                "pid": null,
                "last_seen_at": "2026-11-29T08:00:00Z",
                "unread_count": 0,
                "direct_unread_count": 0,
                "meta": {},
                "waiter_active": false,
                "wake_seq": 0,
                "closed": false
              },
              {
                "peer": "claude-app",
                "runtime": "claude",
                "handle": "5e5e5e5e-0000-4000-8000-000000000001",
                "workspace": "/workspace/app",
                "status": "busy",
                "pid": null,
                "last_seen_at": "2026-11-29T08:00:00Z",
                "unread_count": 0,
                "direct_unread_count": 0,
                "meta": {
                  "integrity": "S-1-16-12288"
                },
                "waiter_active": false,
                "wake_seq": 1,
                "closed": false
              }
            ],
            "claude_sessions": []
          }
        }
      },
      {
        "name": "reply",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "claude-app",
            "to": "agy-lead",
            "body": "the schema is fine",
            "reply_to": "msg_000000000001"
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000002",
            "client_msg_id": null,
            "from": "claude-app",
            "to": "agy-lead",
            "reply_to": "msg_000000000001",
            "priority": "normal",
            "summary": "the schema is fine",
            "body": "the schema is fine",
            "refs": [],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "agy-lead",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      }
    ],
    "self_inject_refused": [
      {
        "name": "the sender registers",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {},
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "register",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "claude-app",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "derived": true,
            "fresh": true
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "claude-app",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "a message is sent",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "agy-lead",
            "to": "claude-app",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ]
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-app",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-app",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "wait",
        "actor": "mod",
        "request": {
          "method": "GET",
          "path": "/api/peers/claude-app/wait",
          "query": {
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "timeout": "25",
            "relay": "1"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "messages",
            "messages": [
              {
                "id": "msg_000000000001",
                "client_msg_id": null,
                "from": "agy-lead",
                "to": "claude-app",
                "reply_to": null,
                "priority": "normal",
                "summary": "please check the schema",
                "body": "please check the schema",
                "refs": [
                  "docs/a.md",
                  "docs/b.md"
                ],
                "created_at": "2026-11-29T08:00:00Z",
                "deliveries": [
                  {
                    "peer": "claude-app",
                    "state": "delivered",
                    "delivered_at": "2026-11-29T08:00:00Z",
                    "acked_at": null,
                    "attempts": 1,
                    "lease_until": "2026-11-29T08:05:00Z",
                    "claimed_by": "5e5e5e5e-0000-4000-8000-000000000001",
                    "last_error": null,
                    "dead_at": null,
                    "not_before": null
                  }
                ],
                "attempts": 1,
                "lease_until": "2026-11-29T08:05:00Z"
              }
            ]
          }
        }
      },
      {
        "name": "nack",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages/msg_000000000001/nack",
          "body": {
            "peer": "claude-app",
            "reason": "not injected into the session: Error: refused: refused by the test",
            "attempt": 1
          }
        },
        "response": {
          "status": 200,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-app",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-app",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 1,
                "lease_until": null,
                "claimed_by": null,
                "last_error": "not injected into the session: Error: refused: refused by the test",
                "dead_at": null,
                "not_before": "2026-11-29T08:00:05Z"
              }
            ]
          }
        }
      },
      {
        "name": "the message is held back",
        "actor": "setup",
        "request": {
          "method": "GET",
          "path": "/api/peers/claude-app/wait",
          "query": {
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "timeout": "0",
            "relay": "1"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "timeout",
            "messages": []
          }
        }
      },
      {
        "name": "the backoff passes",
        "actor": "clock",
        "advance_sec": 2
      },
      {
        "name": "the message is handed out again",
        "actor": "setup",
        "request": {
          "method": "GET",
          "path": "/api/peers/claude-app/wait",
          "query": {
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "timeout": "0",
            "relay": "1"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "timeout",
            "messages": []
          }
        }
      }
    ],
    "self_inject_busy": [
      {
        "name": "the sender registers",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {},
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "register",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "claude-app",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "derived": true,
            "fresh": true
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "claude-app",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "a message is sent",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "agy-lead",
            "to": "claude-app",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ]
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-app",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-app",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "wait",
        "actor": "mod",
        "request": {
          "method": "GET",
          "path": "/api/peers/claude-app/wait",
          "query": {
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "timeout": "25",
            "relay": "1",
            "lease_sec": "3600"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "messages",
            "messages": [
              {
                "id": "msg_000000000001",
                "client_msg_id": null,
                "from": "agy-lead",
                "to": "claude-app",
                "reply_to": null,
                "priority": "normal",
                "summary": "please check the schema",
                "body": "please check the schema",
                "refs": [
                  "docs/a.md",
                  "docs/b.md"
                ],
                "created_at": "2026-11-29T08:00:00Z",
                "deliveries": [
                  {
                    "peer": "claude-app",
                    "state": "delivered",
                    "delivered_at": "2026-11-29T08:00:00Z",
                    "acked_at": null,
                    "attempts": 1,
                    "lease_until": "2026-11-29T09:00:00Z",
                    "claimed_by": "5e5e5e5e-0000-4000-8000-000000000001",
                    "last_error": null,
                    "dead_at": null,
                    "not_before": null
                  }
                ],
                "attempts": 1,
                "lease_until": "2026-11-29T09:00:00Z"
              }
            ]
          }
        }
      },
      {
        "name": "ten minutes of one tool call",
        "actor": "clock",
        "advance_sec": 600
      },
      {
        "name": "renew",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages/msg_000000000001/renew",
          "body": {
            "peer": "claude-app",
            "lease_sec": 3600,
            "attempt": 1
          }
        },
        "response": {
          "status": 200,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-app",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-app",
                "state": "delivered",
                "delivered_at": "2026-11-29T08:00:00Z",
                "acked_at": null,
                "attempts": 1,
                "lease_until": "2026-11-29T09:10:00Z",
                "claimed_by": "5e5e5e5e-0000-4000-8000-000000000001",
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "ack",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages/msg_000000000001/ack",
          "body": {
            "peer": "claude-app"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-app",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [
              "docs/a.md",
              "docs/b.md"
            ],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-app",
                "state": "acked",
                "delivered_at": "2026-11-29T08:00:00Z",
                "acked_at": "2026-11-29T08:10:00Z",
                "attempts": 1,
                "lease_until": null,
                "claimed_by": "5e5e5e5e-0000-4000-8000-000000000001",
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      }
    ],
    "name_clash": [
      {
        "name": "another session holds the name (a peer of another runtime, heard from just now)",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "app-lead",
            "runtime": "antigravity",
            "handle": "other-session",
            "workspace": "/workspace/other",
            "status": "busy"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "app-lead",
            "runtime": "antigravity",
            "handle": "other-session",
            "workspace": "/workspace/other",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {},
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "register_taken",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "app-lead",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "fresh": true
          }
        },
        "response": {
          "status": 409,
          "body": {
            "error": "peer_name_taken",
            "detail": "{\"holder_handle\": \"other-session\", \"status\": \"busy\"}"
          }
        }
      },
      {
        "name": "this process's earlier session holds the name",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "app-lead",
            "runtime": "antigravity",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "status": "busy",
            "takeover": true
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "app-lead",
            "runtime": "antigravity",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {},
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "register_rebind",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "app-lead",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000002",
            "workspace": "/workspace/app",
            "meta": {
              "integrity": "S-1-16-12288"
            }
          }
        },
        "response": {
          "status": 409,
          "body": {
            "error": "peer_name_taken",
            "detail": "{\"holder_handle\": \"5e5e5e5e-0000-4000-8000-000000000001\", \"status\": \"busy\"}"
          }
        }
      },
      {
        "name": "register_takeover",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "app-lead",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000002",
            "workspace": "/workspace/app",
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "takeover": true
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "app-lead",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000002",
            "workspace": "/workspace/app",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      }
    ],
    "gateway": [
      {
        "name": "the sender registers",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "agy-lead",
            "runtime": "antigravity",
            "handle": "conv-agy",
            "workspace": "/workspace/agy",
            "status": "idle",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {},
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "the target registers",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "claude-b",
            "runtime": "claude",
            "handle": "sess-b",
            "workspace": "/workspace/b",
            "meta": {
              "integrity": "S-1-16-12288"
            }
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "claude-b",
            "runtime": "claude",
            "handle": "sess-b",
            "workspace": "/workspace/b",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {
              "integrity": "S-1-16-12288"
            },
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "register",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/peers/register",
          "body": {
            "peer": "agent-bridge-gateway-high",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "meta": {
              "integrity": "S-1-16-12288",
              "role": "gateway"
            },
            "fresh": true
          }
        },
        "response": {
          "status": 200,
          "body": {
            "peer": "agent-bridge-gateway-high",
            "runtime": "claude",
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "workspace": "/workspace/app",
            "status": "busy",
            "pid": null,
            "last_seen_at": "2026-11-29T08:00:00Z",
            "unread_count": 0,
            "direct_unread_count": 0,
            "meta": {
              "integrity": "S-1-16-12288",
              "role": "gateway"
            },
            "waiter_active": false,
            "wake_seq": 0,
            "closed": false
          }
        }
      },
      {
        "name": "a message for the target",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "agy-lead",
            "to": "claude-b",
            "body": "please check the schema"
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-b",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-b",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "wait",
        "actor": "mod",
        "request": {
          "method": "GET",
          "path": "/api/peers/agent-bridge-gateway-high/wait",
          "query": {
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "timeout": "25",
            "relay": "only"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "messages",
            "messages": [],
            "relay": [
              {
                "peer": "claude-b",
                "handle": "sess-b",
                "message": {
                  "id": "msg_000000000001",
                  "client_msg_id": null,
                  "from": "agy-lead",
                  "to": "claude-b",
                  "reply_to": null,
                  "priority": "normal",
                  "summary": "please check the schema",
                  "body": "please check the schema",
                  "refs": [],
                  "created_at": "2026-11-29T08:00:00Z",
                  "deliveries": [
                    {
                      "peer": "claude-b",
                      "state": "delivered",
                      "delivered_at": "2026-11-29T08:00:00Z",
                      "acked_at": null,
                      "attempts": 1,
                      "lease_until": "2026-11-29T08:05:00Z",
                      "claimed_by": "gw:agent-bridge-gateway-high",
                      "last_error": null,
                      "dead_at": null,
                      "not_before": null
                    }
                  ],
                  "attempts": 1,
                  "lease_until": "2026-11-29T08:05:00Z"
                }
              }
            ]
          }
        }
      },
      {
        "name": "ack",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages/msg_000000000001/ack",
          "body": {
            "peer": "claude-b"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "id": "msg_000000000001",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-b",
            "reply_to": null,
            "priority": "normal",
            "summary": "please check the schema",
            "body": "please check the schema",
            "refs": [],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-b",
                "state": "acked",
                "delivered_at": "2026-11-29T08:00:00Z",
                "acked_at": "2026-11-29T08:00:00Z",
                "attempts": 1,
                "lease_until": null,
                "claimed_by": "gw:agent-bridge-gateway-high",
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "reply_for_target",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "claude-b",
            "to": "agy-lead",
            "body": "the schema is fine",
            "reply_to": "msg_000000000001"
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000002",
            "client_msg_id": null,
            "from": "claude-b",
            "to": "agy-lead",
            "reply_to": "msg_000000000001",
            "priority": "normal",
            "summary": "the schema is fine",
            "body": "the schema is fine",
            "refs": [],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "agy-lead",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "another message for the target",
        "actor": "setup",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "agy-lead",
            "to": "claude-b",
            "body": "one more thing"
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000003",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-b",
            "reply_to": null,
            "priority": "normal",
            "summary": "one more thing",
            "body": "one more thing",
            "refs": [],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-b",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "wait_again",
        "actor": "mod",
        "request": {
          "method": "GET",
          "path": "/api/peers/agent-bridge-gateway-high/wait",
          "query": {
            "handle": "5e5e5e5e-0000-4000-8000-000000000001",
            "timeout": "25",
            "relay": "only"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "messages",
            "messages": [],
            "relay": [
              {
                "peer": "claude-b",
                "handle": "sess-b",
                "message": {
                  "id": "msg_000000000003",
                  "client_msg_id": null,
                  "from": "agy-lead",
                  "to": "claude-b",
                  "reply_to": null,
                  "priority": "normal",
                  "summary": "one more thing",
                  "body": "one more thing",
                  "refs": [],
                  "created_at": "2026-11-29T08:00:00Z",
                  "deliveries": [
                    {
                      "peer": "claude-b",
                      "state": "delivered",
                      "delivered_at": "2026-11-29T08:00:00Z",
                      "acked_at": null,
                      "attempts": 1,
                      "lease_until": "2026-11-29T08:05:00Z",
                      "claimed_by": "gw:agent-bridge-gateway-high",
                      "last_error": null,
                      "dead_at": null,
                      "not_before": null
                    }
                  ],
                  "attempts": 1,
                  "lease_until": "2026-11-29T08:05:00Z"
                }
              }
            ]
          }
        }
      },
      {
        "name": "nack",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages/msg_000000000003/nack",
          "body": {
            "peer": "claude-b",
            "relay": "agent-bridge-gateway-high",
            "reason": "access to the path is denied",
            "attempt": 1
          }
        },
        "response": {
          "status": 200,
          "body": {
            "id": "msg_000000000003",
            "client_msg_id": null,
            "from": "agy-lead",
            "to": "claude-b",
            "reply_to": null,
            "priority": "normal",
            "summary": "one more thing",
            "body": "one more thing",
            "refs": [],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "claude-b",
                "state": "pending",
                "delivered_at": null,
                "acked_at": null,
                "attempts": 1,
                "lease_until": null,
                "claimed_by": null,
                "last_error": "access to the path is denied",
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "the target takes it itself",
        "actor": "setup",
        "request": {
          "method": "GET",
          "path": "/api/peers/claude-b/wait",
          "query": {
            "handle": "sess-b",
            "timeout": "0",
            "relay": "1"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "status": "messages",
            "messages": [
              {
                "id": "msg_000000000003",
                "client_msg_id": null,
                "from": "agy-lead",
                "to": "claude-b",
                "reply_to": null,
                "priority": "normal",
                "summary": "one more thing",
                "body": "one more thing",
                "refs": [],
                "created_at": "2026-11-29T08:00:00Z",
                "deliveries": [
                  {
                    "peer": "claude-b",
                    "state": "delivered",
                    "delivered_at": "2026-11-29T08:00:00Z",
                    "acked_at": null,
                    "attempts": 2,
                    "lease_until": "2026-11-29T08:05:00Z",
                    "claimed_by": "sess-b",
                    "last_error": null,
                    "dead_at": null,
                    "not_before": null
                  }
                ],
                "attempts": 2,
                "lease_until": "2026-11-29T08:05:00Z"
              }
            ]
          }
        }
      },
      {
        "name": "unroutable",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/messages",
          "body": {
            "from": "agent-bridge-gateway-high",
            "to": "agent-bridge-gateway-high",
            "observe_only": true,
            "body": "[unroutable reply from stranger] anyone there?"
          }
        },
        "response": {
          "status": 201,
          "body": {
            "id": "msg_000000000004",
            "client_msg_id": null,
            "from": "agent-bridge-gateway-high",
            "to": "agent-bridge-gateway-high",
            "reply_to": null,
            "priority": "normal",
            "summary": "[unroutable reply from stranger] anyone there?",
            "body": "[unroutable reply from stranger] anyone there?",
            "refs": [],
            "created_at": "2026-11-29T08:00:00Z",
            "deliveries": [
              {
                "peer": "agent-bridge-gateway-high",
                "state": "acked",
                "delivered_at": "2026-11-29T08:00:00Z",
                "acked_at": "2026-11-29T08:00:00Z",
                "attempts": 0,
                "lease_until": null,
                "claimed_by": null,
                "last_error": null,
                "dead_at": null,
                "not_before": null
              }
            ]
          }
        }
      },
      {
        "name": "peers",
        "actor": "mod",
        "request": {
          "method": "GET",
          "path": "/api/peers"
        },
        "response": {
          "status": 200,
          "body": {
            "peers": [
              {
                "peer": "agent-bridge-gateway-high",
                "runtime": "claude",
                "handle": "5e5e5e5e-0000-4000-8000-000000000001",
                "workspace": "/workspace/app",
                "status": "busy",
                "pid": null,
                "last_seen_at": "2026-11-29T08:00:00Z",
                "unread_count": 0,
                "direct_unread_count": 0,
                "meta": {
                  "integrity": "S-1-16-12288",
                  "role": "gateway"
                },
                "waiter_active": false,
                "wake_seq": 0,
                "closed": false
              },
              {
                "peer": "agy-lead",
                "runtime": "antigravity",
                "handle": "conv-agy",
                "workspace": "/workspace/agy",
                "status": "idle",
                "pid": null,
                "last_seen_at": "2026-11-29T08:00:00Z",
                "unread_count": 1,
                "direct_unread_count": 1,
                "meta": {},
                "waiter_active": false,
                "wake_seq": 1,
                "closed": false
              },
              {
                "peer": "claude-b",
                "runtime": "claude",
                "handle": "sess-b",
                "workspace": "/workspace/b",
                "status": "busy",
                "pid": null,
                "last_seen_at": "2026-11-29T08:00:00Z",
                "unread_count": 1,
                "direct_unread_count": 1,
                "meta": {
                  "integrity": "S-1-16-12288"
                },
                "waiter_active": false,
                "wake_seq": 3,
                "closed": false
              }
            ],
            "claude_sessions": []
          }
        }
      }
    ],
    "gateway_launch": [
      {
        "name": "ensure",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/gateways/ensure",
          "body": {
            "peer": "claude-app",
            "integrity": "S-1-16-12288"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "launch": true,
            "name": "agent-bridge-gateway-high",
            "cwd": "<bridge data folder>/gateway",
            "lease_sec": 90
          }
        }
      },
      {
        "name": "ensure_again",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/gateways/ensure",
          "body": {
            "peer": "claude-app",
            "integrity": "S-1-16-12288"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "launch": false,
            "reason": "lease"
          }
        }
      },
      {
        "name": "the launch lease runs out without a gateway",
        "actor": "clock",
        "advance_sec": 100
      },
      {
        "name": "ensure_after_expiry",
        "actor": "mod",
        "request": {
          "method": "POST",
          "path": "/api/gateways/ensure",
          "body": {
            "peer": "claude-app",
            "integrity": "S-1-16-12288"
          }
        },
        "response": {
          "status": 200,
          "body": {
            "launch": true,
            "name": "agent-bridge-gateway-high",
            "cwd": "<bridge data folder>/gateway",
            "lease_sec": 90
          }
        }
      }
    ]
  }
}
