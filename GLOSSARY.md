# One_For_All

A compounding knowledge memory for security assessments: agents and people capture what they learn as linked nodes, and agents recall only what a task needs.

## Language

**Graph**:
A separate, self-contained body of knowledge; nodes link only within their own graph.
_Avoid_: knowledge base, KB (outside code paths)

**Personal graph**:
A graph owned and edited by one person on their own machine.
_Avoid_: local graph, private graph

**Shared graph**:
A graph that several people's agents and web UIs read and write at the same time.
_Avoid_: team graph, central graph, remote graph

**Graph server**:
The one service that hosts shared graphs; every read and write of a shared graph goes through it.
_Avoid_: backend, API, database

**Publish**:
To turn a personal graph into a shared graph by uploading it to the graph server once; the two do not stay in sync.
_Avoid_: sync, push, upload (as the verb for this)

**Export**:
To produce a markdown copy of a graph that is not kept in step with the original.
_Avoid_: sync, pull, download

**Node**:
One unit of knowledge in a graph (a technique, tool, reference, lesson, workflow, reporting insight or vuln class).
_Avoid_: entry, note, document, record

**Slug**:
A node's kebab-case identifier, unique within its graph.
_Avoid_: id, key, name

**Member**:
A person given access to a particular shared graph, with exactly one role in it.
_Avoid_: user, collaborator, teammate (in specs)

**Role**:
What a member may do in a shared graph: a reader recalls and browses, a writer also changes nodes, and an admin also manages members and the graph itself.
_Avoid_: permission, access level

**Author**:
The person whose agent or edit last wrote a node in a shared graph.
_Avoid_: owner, user, creator

**Rule**:
A node whose instruction is given to every session as a standing instruction from the person running it.
_Avoid_: pinned node (a pin is only one way a node becomes a rule), policy

**Edit**:
A change to what a node says: its body, summary, tags, links or confidence.
_Avoid_: update, write (when the distinction from a bump matters)

**Revision**:
One saved state of a node, with its author and time; a shared graph keeps every revision of every node.
_Avoid_: version (except for the edit-conflict check), snapshot, history entry

**Disabled node**:
A node kept in its graph but left out of recall and rules until re-enabled.
_Avoid_: archived, retired, hidden

**Deleted node**:
A node removed from its graph; on a shared graph it can be restored for 30 days before it is purged.
_Avoid_: disabled node, trashed

**Bump**:
An increase to a node's use or reinforcement count, recording that the node was recalled or confirmed.
_Avoid_: edit, update

**JOURNAL**:
The record of every change to a graph and who made it.
_Avoid_: log, history, changelog

**INDEX**:
The generated hub page listing a graph's nodes for humans and agents.
_Avoid_: index (unqualified)

**Search index**:
The structure that makes a graph's nodes searchable by relevance.
_Avoid_: index (unqualified), INDEX
