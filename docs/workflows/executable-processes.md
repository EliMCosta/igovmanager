# Executable processes

[Workflows](README.md) · [Process catalog](process-catalog.md) · [Execution monitoring](process-execution-monitoring.md) · [Process connectors](../reference/integrations.md#process-connectors)

An organizational process can be **executed by the platform**: its approved TO BE model compiles to a deployment, and the engine runs instances of it. People get tasks, timers and messages move the instances, service tasks act on the platform or call external systems, and monitoring observes every instance. A process whose model is not executable stays documentary and is executed outside the platform.

## Modeling an executable TO BE

Check **Run on the platform** on the process (or its pool) in the modeler of the TO BE. Each save of the draft checks it as approval does and keeps it all the same: the modeler marks each element that has a problem with a badge and lists the problems under the diagram, each named by the element's name and code, such as `Review request (UT-0003): Choose who performs this task.`; selecting one selects its element. Whoever reads the model sees the same list. Approving the model compiles it again, and every problem blocks the approval, each listed apart. A generic task gets a warning: it is only recorded. A model holds one executable process; draw it in an expanded pool when the model has a collaboration.

**Element codes.** Every element gets a readable code: a type prefix and a number of the process sequence, such as `UT-0003` for a user task or `GX-0007` for an exclusive gateway. The server assigns the codes and keeps them while the element stays in the model's lineage, so a number is never reused. The modeler shows the code read-only; the id field cannot be edited. Incidents, tasks, monitoring and the API name elements by code, shown with the process code (`BPM.UT-0003`).

**Unit line.** A process reaches only its unit line: its unit, the units above it and the units below it; sibling and cousin units are out of reach. The units of tasks and lanes, the **Unit** of **Create task**, the processes a call activity calls and the target process of a message must belong to it. The modeler offers only those, approval refuses others, and each call, send and task checks again, since units can move: a called process outside the line is a CALL incident, a message target outside it a SERVICE incident of the sender, a task whose unit left it an EXPRESSION incident and a **Create task** whose unit left it a SERVICE error. Connectors are the exception: a connector serves only the processes of its own unit, never those of a unit above or below it, so each unit has its own connectors and secrets and a receiver can tell the units apart.

**Consent between processes.** A process calls or messages another only if its owner can operate the target (is its owner, or executes processes in its unit), the rule an API caller faces. Approval refuses a model that calls or messages a process its owner cannot operate, and each call and send checks again, since owners and rights change: a refused call is a CALL incident, a refused message a SERVICE incident of the sender.

The **Execution** group comes first in the properties panel and holds what the engine needs, chosen from lists and plain fields rather than typed as syntax:

- the [performer](#performers) of a task or lane: a **Person** (up to 500 people of the unit line who carry out tasks; a role or capability reaches more), a **Role**, a **Capability**, the **Starter**, the **Process owner** or an **Expression (advanced)**; its **Unit**, **Task template** and **Due in** time, and the **Initial values** of the template's fields (choosing another template clears them; approval refuses values without a template or of a field the template no longer has active, which **Remove unknown initial values** clears);
- the **Action** of a service task, with one field per [parameter](#service-actions-and-connectors); **Set variables** and the **Request body** of an **HTTP call** take one `name=value` per line; choosing another action clears the parameters;
- what a call activity **Calls**: a process of the unit line, whose **Parameters** and **Result variable** follow, or a task template;
- the **Target process** of a send task or message throw and the **Message** it sends (`govtic:message`): a list of the messages the target's live or pilot version waits for, else typed (a connector, or a target not deployed yet); approval refuses a message that the live or pilot version of the target does not wait for (a start, receive or catch of that name), and checks no target without either, so two processes can be designed together; a send to the process itself names a message that the model being approved waits for;
- when a timer fires: **After a duration**, **On a date**, or **Repeat every** a duration a number of **Times** (1 to 1,000), from an optional **Starting** date;
- what a start event **Starts on** (a person or the API, or a [record event](#record-events)), the **Start form** of a start by a person or the API (see [start forms](#start-forms)) and the record event a conditional catch or boundary event waits for, the correlation of a message, the condition of a flow.

A duration is a number and a unit; a due time is a day, in working days, weeks or months. **Other value (advanced)** takes any ISO 8601 duration or a [value](#values-and-expressions). The modeler offers only the processes the process owner can operate. In an executable process, **Change element** offers only the elements and event definitions in the table below, and no loop or multi-instance marker; a documentary model offers them all. The palette, the context pad, the menus, the element types and the library's own groups are in the reader's language.

| Element | Prefix | What the engine does |
| --- | --- | --- |
| Start event: none, message, timer, conditional | `SE` | Starts an instance: by a person or the API (none), a message, a timer, or a record event. A start inside a subprocess takes no trigger. |
| User task | `UT` | Creates a platform task for its performer (see [process tasks](#process-tasks)), with an optional task template, the **Initial values** of the template's fields (`govtic:preset`) and a due time. Completing the task merges the task's custom fields into the instance variables. |
| Manual task | `MT` | Like a user task, confirmed when done outside the platform. |
| Task (generic) | `T` | Passes through: it documents a step done outside the platform. |
| Service task | `ST` | Runs its [action](#service-actions-and-connectors): **Set variables**, **Notify**, **Create task**, **Update record** or **HTTP call**. |
| Send task, message throw event | `SD`, `IT` | Sends its **Message** (`govtic:message`, else its BPMN message) to its **Target process**, or calls a **Connector**; without either it is only recorded. |
| Receive task, message catch event | `RC`, `IC` | Waits for a message, matched by name and correlation key. |
| Timer catch event | `IC` | Waits for a date, a duration or a cycle. |
| Conditional catch event | `IC` | Waits for a [record event](#waiting-for-record-events). |
| Boundary event: timer, message, conditional, error | `BE` | Interrupts its activity (or not, for timers, messages and record events); an error boundary always interrupts. |
| Exclusive gateway | `GX` | Takes the first flow whose condition holds, else the default flow. With one outgoing flow it merges. |
| Parallel gateway | `GP` | Splits into every flow; with several incoming flows it waits for all of them. |
| Event-based gateway | `GE` | Waits for the events after it; the first to fire wins. |
| Subprocess | `SP` | Runs its inner flow from its one start event without a trigger. |
| Call activity | `CA` | Calls another process (by code) as a child instance, or a task template (`task-template:<id>`) as a task performed as its lane says (approval refuses one whose lane names no performer), which takes no parameters or result. The child's variables are the call's parameters (`name=value`, see [values and expressions](#values-and-expressions), worked out from the caller's variables), nothing else; with a result variable, the caller gets all the child's variables as that one variable when it completes, else nothing. |
| End event: none, error | `EE` | Ends its path; an error end throws its error code to the boundaries around it, else the instance fails. |

Gateways other than these, signal, escalation, compensation and link events, event subprocesses, script and business rule tasks, and multi-instance and loop markers are refused, each problem saying what to use instead.

**What this process will do.** Whoever reads an executable TO BE that compiles sees, on its model page, a table of what it will do: each step's code, name and kind (`Service Task · Notify`), and its settings in the panel's words: who performs it (a person, `Role · Analysts`, a capability, the starter or the owner, and when it comes from the lane), its unit, task template, due time (`3 working days`) and initial values; a service action's recipient, title, performer, template, unit, task action, connector, method and path; what a send or a call targets, with its message and result variable; when a timer fires (`After 2 days`, `Every 1 month, 12 times`); the record event of a start or a wait, and the **Start form** of a start by a person; and the paths of a gateway, `→ Approve (UT-0004): amount > 1000` or `otherwise`, in the order they are tried. It names records instead of giving ids (a task template deleted since approval shows its id) and never shows an instance's data: what an HTTP call, a send or a call passes and what a set writes appear by their names only. A model that does not compile lists its problems instead; an approved one shows its deployment. In the modeler the table describes the model as saved when the page opened and is hidden once the diagram changes. The process page shows it under **Execution** for the version in force, else the pilot one, and at implementation the cycle links to it before adoption. The saved activity list under the diagram names each element's kind in the same words and the reader's language (`User Task`, `Sequence Flow`, `Lane Set`).

## Values and expressions

Every value a modeler types (the parameters of a service task, a message or a call, the **Initial values** of a task, due times and timers) is **text as written**. Two marks make it depend on the case:

| Written | Gives |
| --- | --- |
| `Request approved`, `done`, `P3D` | That text. `done` is the text "done", not a variable. |
| `Request {business_key} approved`, `{record.label}` | The text with each `{name}` replaced by the case value of that name; a dot reads a key of a record. A missing value inserts nothing. |
| `{amount}`, `{record}` | A value that is exactly one placeholder keeps its kind: the number, the record, the list. |
| `=amount * 2`, `=lower(name)` | The result of the expression after the `=`. |

Inside a text, a number is written plainly (`3`, not `3.0`), a boolean as `true` or `false`, null as nothing, and a list or record as compact JSON. A brace that does not close a placeholder stays as written; approval refuses text between braces that is not a name (`{a b}`, `{1}`), so to write braces as text use an expression, such as `='{"a": 1}'`. Filled text is limited to 10,000 characters.

**Conditions** (of sequence flows and record events) and **correlation keys** are expressions without the `=`: `amount > 1000`, `order_id` (the variable). An expression performer is written `=expression`.

All expressions use one safe expression language, a small subset of Python syntax over the instance variables:

- values: numbers, texts in quotes, `true`, `false`, `null`, lists `[1, 2]`;
- variables by name; `a.b` and `a["b"]` read the key `b` of the record `a`, `a[0]` a position of a list; a missing key is `null`;
- operators: `and`, `or`, `not`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in`, `+`, `-`, `*`, `/`, `%`;
- functions: `len`, `lower`, `upper`, `today()` (the local date as `YYYY-MM-DD`), `days(date, n)` (the date `n` days after a date or date-time, before it when `n` is negative, as `YYYY-MM-DD`: `days(record.current_end_date, -30)`).

Equality never converts kinds (`1 == true` is false). Only numbers with numbers, or texts with texts, can be ordered. Texts and lists can be added. Expressions are limited to 1,000 characters; numbers to 10^15; texts and lists to 10,000 items. Besides the variables, `business_key` and `starter` (the user id of who started the instance) are available to expressions and placeholders.

The names `record` (the record of a record event), `business_key` and `starter` are reserved for the platform. The variables of a start, a message payload and the parameters of a call are refused when they name one at their top level (the API answers 400), and approval refuses a model that sets one with a **Set variables** parameter, a result variable, the parameters of a call or the parameters of a message to a process, or that uses a task template with an active field of that name (a user task, a call of the template or a start form: rename the field). A done task never writes a reserved name into the variables, whatever its fields hold.

A failing expression, or a value that cannot be worked out (such as a due time that is no duration), opens an incident on its element.

**Timers and due times** are ISO 8601: a date (`2026-11-01` or `2026-11-01T09:00:00Z`, with a time zone), a duration (`P3D`, `PT4H`, `P2W`, `P6M`, `P1Y2M10D`) or a cycle (`R3/PT1H`, `R12/P1M`, `R3/2026-11-01T09:00:00Z/P1D`, 1 to 1,000 repetitions). Before the `T` the `M` is months (`P1M`), after it minutes (`PT1M`). Years and months are calendar months of local time: a day the month lacks becomes its last (31 January plus `P1M` is 28 February, or 29 in a leap year). A duration with months or years is added in local wall-clock time (the months, then the rest), so it keeps the clock time when daylight saving time changes, whereas one without months counts exact elapsed time from the moment it is set (`P30D` set at 07:00 before the change falls at 08:00 after it). A cycle counts every repetition from its start date, or from the moment it is set when it has none (the moment the version of a timer start goes live, the moment a catch or boundary event is reached), so a monthly one does not drift (set on 31 January, it fires on 28 February, 31 March, 30 April). A duration, each step of a cycle and a due time last at least one minute (`PT1M`) and at most 100 years; a shorter or longer one is refused, so a cycle cannot fire its repetitions in a burst. A timer or a due time may also be a value, such as `{deadline}`, `P{days}D`, `=deadline` or `=days(record.current_end_date, -30)` (30 days before the contract ends), which gives the ISO 8601 text when the timer is set or the task is created; a timer start takes neither, since no variables exist before it starts. A task's due time adds the months, then counts days (a week is five) as working days of the institutional calendar, and a due time that falls on a day off, through months or hours, moves to the next working day.

## Performers

The **Performer** of a user task, a manual task or a lane (`govtic:performer`), and the **Recipient** of **Notify** and the **Performer** of **Create task** (their `to` parameter), name who acts:

| Performer | Who |
| --- | --- |
| **Starter** (`starter`) | The user who started the instance (for a [record event](#record-events), the person whose write raised it, such as a requester); the process owner when nobody did or an API service account did. |
| **Process owner** (`owner`) | The process owner. |
| **User** (`user:<id>`) | The **Person** chosen: an active user of the process unit line. |
| **Role** (`role:<id>`) | Anyone holding the access role in the task unit (a pool task). |
| **Capability** (`capability:<code>`) | Anyone holding the capability in the task unit (a pool task). |
| **Expression (advanced)** (`=expression`) | The person whose id the expression gives: an active user of the process unit line. |

A task without its own performer takes its lane's (or the enclosing lane's); a task without either is refused. The task unit is the task's own, else its lane's, else the process unit.

A person named as a **User** or by an **Expression**, as the performer of a task, the recipient of **Notify** or the performer of **Create task**, must be an active person of the process unit line: someone holding a role in the process unit, a unit above it or below it, or a global role, and not a technical account. Anyone else fails the step at run time: an EXPRESSION incident for a task, a SERVICE error for an action. The person a task goes to, whoever its performer names (the starter, the owner, a user or an expression), must also carry out tasks in the task unit, as completing it requires: otherwise no task is created and the step stops with an EXPRESSION incident naming the unit (the person is in its details, for the operators); grant them that right and **Retry**. So a task for the **Starter**, as in the [requests](#requests) pattern, sits in a unit where the requesters carry out tasks; to tell the requester something, use **Notify**. Approval checks that a **User** performer exists and is active and, for a task (its own performer or its lane's, a call of a task template included), that the person carries out tasks in the task unit; the check at run time is the gate, since roles change.

## Process tasks

A user task, a manual task and a call of a task template create a platform task titled with the step's name (else its code) and the instance's title (the label of its record, else its reference), such as `Review request · CASE-7`, cut at 240 characters; a test run's begins with `Test · `. Its description is the element's documentation, with its `{name}` placeholders filled in as [values](#values-and-expressions) are, so `{amount}` shows the case data the modeler chose to show; a documentation whose filled text would pass 10,000 characters stays as written.

**Pre-filled fields.** The active fields of the task's template start with a value: each takes its initial value, else the variable of its key, else that key of the record's `fields` (the answers of a [request](#requests)), typed as the field is (a number field takes `"1200.50"` as 1200.5, a text field a number or a yes/no as a text reads it, `12` or `true`). A record fits no field, and a list only a labels field, which takes nothing but a list of texts. A value the field refuses, such as a text in a date field, is left for the performer to fill in. No other variable reaches the task, and `record` itself never does.

**Notices.** The assignee is notified (`Process task: Review request · CASE-7`, with the process name and the instance's title). A pool task notifies, when a task pool policy opens its pool to self-claim in the task unit, the people who may take it on: those who hold its role or capability and take on tasks in that unit, at most 50. A closed pool notifies nobody. Once someone takes the task on or it is assigned, the others' notices settle, and all of them settle when it closes. A task returned to the pool does not notify its pool again: the engine notifies once, when it creates the task, after the step's changes are saved.

**Who sees them.** A process task carries case data, so it is seen only by its assignee, by the members of its pool who may take it on (its title, description and fields, before they claim it), and by the process operators (the process owner and whoever executes processes in the process unit) who manage tasks in its unit or follow it; not by the process's other readers. Auditors read the audit trail, which names a process task by its title and keeps its description, its fields and the source data stored with it as a [keyed digest](#monitoring), not in clear. On the instance page, **Current activity** names each current step, and its task for the operators only, linked when they may open it.

**The task page** names its origin: the process, the step code (`BPM.UT-0003`) and the instance's title. The origin links to the instance, and **Open at source** opens it, only for whoever reads the process; a performer who does not sees neither, since the instance page would answer 404.

## Triggers

| Start | How it starts |
| --- | --- |
| None | An [operator](#who-sees-instance-data) of the process (its owner, or whoever executes processes in its unit) on its [start page](#start-forms), or `POST /api/v1/portfolio/processes/<id>/instances/` (with `element`, `variables`, `business_key`, the [reference](#start-forms), and `test`). |
| Message | `POST /api/v1/portfolio/processes/<id>/messages/` with `name`, `correlation_key`, `payload` and optionally `test`. The message goes to the one element waiting for that name and key, else starts an instance at the message start (the key becomes its reference and the payload its variables). An `Idempotency-Key` header makes a repeated call return the first result (the key is remembered for the [retention period](#retention-of-finished-instances)); the same key with another message is refused with 422. Keys belong to their caller: two callers using the same key start their own instances and never see each other's result. Several waiting elements answer 409, nothing waiting 404. |
| Timer | At its date, after its duration from going live (the adoption of its version), or on each cycle repetition, counted from going live when the cycle has no start date. A start missed while the worker was down fires once and moves to its next time. The process page shows when each timer start fires next. |
| Record event | A business event of a record of the platform: see [record events](#record-events). |

The process page lists the start triggers in words, such as "Record event: Contract · Renewal decision becomes · Renew · when record.current_value > 100000"; a message start also shows its API endpoint.

An instance started by another process's message counts one hop more than its sender, and a called instance as many as its caller. The eleventh start in a row is refused, with a SERVICE incident on the sender, so processes that message each other cannot loop. API `Idempotency-Key` values starting with `govtic:` are reserved for these internal sends and refused with 400.

### Start forms

**Start instance** in the process page header, shown to the people who can start the process (disabled, with the reason, when it cannot start), opens its start page, which first lists the start events a person starts when there are several; under **Execution**, a **Start instance** link for each of them, named by the event's name when there are several, opens its form directly. The page asks for a **Reference (optional)**, the instance's reference (`business_key`), such as a protocol number: it names the case to whoever reads the process and in its tasks' titles, which task lists and the audit trail show past the [retention period](#retention-of-finished-instances) too, so don't use personal data; the **Test run** box (ticked and required when only a test run can start) and the fields of the start's form. A test run starts the pilot version, when there is one: when its form requires other fields, the page asks for them before it starts.

A top-level start event that a person or the API starts may take a task template as its **Start form** (`govtic:template`). The page shows the template's active fields, the required ones marked, and their values become the instance's variables, named by the field keys and typed as the fields are (a number field gives a number, a date field an ISO date such as `2026-11-02`), so tasks of the same template later in the process can use them. The API checks its `variables` the same way: a key that is not a field of the form, or an empty required field, answers 400, and inactive fields are dropped; a start without a form takes them as they are. A call activity skips the form: the child gets only the call's parameters. Approval refuses a form on any other start event (a message, timer or record start, or a start inside a subprocess), a template that is not active and a field named like a reserved variable; the modeler shows a form that the replace menu or a copy leaves on another start event, so it can be cleared, and choosing a record type clears it.

### Record events

A top-level start event **Starts on** a record type, or on **A person or the API**; choosing a type makes it a conditional start (`govtic:objectType`), which the diagram marks, and a conditional start added from the palette asks for one. A record type that the replace menu or a copy leaves on an event that is not a record event stays shown, so it can be cleared (approval refuses it there). Its **Event** is one of the type's moments and, for a state or a date, its **Value** (`govtic:trigger`):

| Record type | Events | For example |
| --- | --- | --- |
| Task | created, received; Status or Priority becomes; days before or after its Due date or Deadline | A request form: a task of the template "Purchase request" is created, or received by its performer (with **Task template**). |
| Project | created; Status becomes; days before or after its Planned start or Planned end | A project becomes Active; 30 days before its planned end. |
| Contract | created; Status, Phase or Renewal decision becomes; days before or after its Current end date | The renewal decision becomes Renew; 90 days before the contract ends. |
| Change | created; Status becomes; days before or after its Planned start | A change is approved; 1 day before it starts. |
| Risk | created; Status becomes; days before or after its Next revision or Deadline | A risk is closed; 7 days before its next review. |
| Demand | created; State becomes | A demand is satisfied. |
| GLPI ticket | created; Kind becomes | An incident is registered. |

| Moment | Text | When |
| --- | --- | --- |
| Created | `created` | The record is created. |
| Received | `received` | A task gets a new assignee: at its creation, an assignment, a claim or a reassignment; not a return to the pool. |
| *Field* becomes *value* | `state:<field>:<value>` | A state field takes that value; a new record takes its first one. |
| *Date* — days before/after | `date:<field>:<days>` | 360, 180, 120, 90, 60, 30, 15, 7, 3 or 1 day before the date, on the day, or 1, 3, 7, 15 or 30 days after it (`date:current_end_date:-90`). |

A task event may be limited to a **Task template** (`govtic:filter`). The optional **Condition** reads the `record` variable, made from the record as saved when the start runs: the type's listed fields (amounts as numbers; never descriptions, notes or contact data), its `label` and, for a task of the template, that template's `fields`, such as `record.current_value > 100000` or `record.fields.approved == 'yes'`. The instance gets that `record`, the record's id as its reference, and its label as its title.

**Date events.** A daily job starts a date event for each record whose day came in the last seven days, so a worker that was down or a record registered late still starts it, once per process, start event, record and date: a version adopted later starts no second instance, a date moved on (a contract extended) starts again, and a record in an ended state (a done task, a closed contract) is skipped.

**How they run.** Starts run as jobs after the triggering operation commits; a start reads the record as saved when its job runs, without checking that the event still holds then (a wait checks it), and the job's result says why a record started nothing. Only the triggers of the version in force count, and none of a suspended, retiring or retired process. A record event starts a process of the record's unit or of a unit above it; a root unit's process also sees records without a unit. A condition that cannot be evaluated starts nothing and notifies the process owner, once a day. The engine's own writes (creating its tasks, **Create task**, **Update record**) never start nor wake processes, nor does any later change of a process task; a task that **Create task** created raises events once people change it. A process starts another by sending it a message.

**Start for this record.** Under **Execution** on the process page, operators start a record-event start by hand for a record they choose: one of the latest 100 records of its type that they read and that the event reaches (in the process unit or a unit below it; a root unit's process also offers records without a unit), never an engine task, of the trigger's template and, for a date event, with that date. With **Test run** it pilots the start; without, it makes up for a start that an event missed. It starts as the event would, checking the record as saved: that it is in reach and of the template, that it has the person (received) or the state (*Field* becomes *value*) its event names, that it has the date of a date event and is not in an ended state, and that the condition holds. A record that fails a check is refused with the reason, such as "The record does not match the event: Task · Status becomes · Completed." or "The condition does not hold.". A date event's day is not checked, as a recovery may come late, nor whether the record already started an instance. A test run starts the pilot version, when there is one, whose start event must also start on records of the type. The API starts no record events.

### Waiting for record events

A conditional catch or boundary event waits until a record has an event of the same catalog (**Record type**, **Event** and **Value**: `govtic:objectType` and `govtic:trigger`): received or a state field taking a value, such as "the task is done" (`state:status:DONE`); creations and dates only start processes. It waits for the record whose id its **Record** (`govtic:correlation`) gives, an expression such as `created_task` (the result variable of a **Create task**), else, when empty, for the record the instance is about. That record must exist and belong to the process unit line (the process unit, a unit above it, where **Create task** may put its task, or a unit below it; a root unit's process also sees records without a unit); otherwise the element gets an EXPRESSION incident (a test run creates no records, so its **Create task** result names none). A record already in the state, or with its person, passes at once.

Each event of the record wakes the wait through a job, which reads the record as saved when it runs: an event that no longer holds then (a task reopened since) keeps it waiting, and so does its optional condition when it does not hold. The condition reads the instance's variables and, as `record`, the waited record as saved then: its listed fields, its `label` and, for a task with a template, that template's `fields`, such as `record.fields.amount > 1000`; one that cannot be evaluated keeps waiting and notifies the process owner, once a day. When the wait is for the instance's own record, that record as saved then becomes its `record` variable, so the steps after it read what the performer filled in. A non-interrupting boundary runs again at each event. Records the engine changes wake nothing, the message API never delivers to these waits, and test instances wait for real records, as pilots run with real people. The instance page lists each wait in words, such as "Task · Status becomes · Completed", with the label of the waited record for operators.

## Service actions and connectors

| Action | Parameters | Effect |
| --- | --- | --- |
| **Set variables** (`set`) | One value per variable | Sets the variables. |
| **Notify** (`notify`) | **Recipient** (`to`), **Title**, **Message** | Notifies the recipient: one user, or the eligible users of a role or capability in the instance unit (at most 50), after the step's changes are saved. A test run resolves the recipients too, so a pilot fails where a real run would, but notifies only its starter; the tasks of a test run still go to the real performers. |
| **Create task** (`createTask`) | **Title**, **Performer** (`to`), **Task template**, **Unit**, **Due in** (`due_in`), **Description** | Creates a task as the process owner; its id goes to the result variable (`govtic:result`). A test run creates none. |
| **Update record** (`updateRecord`) | **Task action** (`action`), **Justification** | Moves the task the instance is about (started by a task event) as the process owner; approval refuses it in a process without a start on a task event. A test run moves nothing. |
| **HTTP call** (`http`) | **Request body**: any values, sent as JSON | Calls a **Connector** with a **Method** and a relative **Path**; a 2xx answer fills the **Result variable**. |

Parameters are [values](#values-and-expressions), except the recipient or performer (`to`), the task template and the unit (chosen from lists) and the due time (a duration, which may itself be a value). The **Task action** is one of **Start / resume**, **Wait**, **Block**, **Finish**, **Cancel** and **Reopen** (`start`, `wait`, `block`, `done`, `cancel`, `reopen`): approval refuses another plain one, while an `=expression` or a `{placeholder}` is checked as the step runs.

An action that fails is the error `SERVICE`, caught by a boundary with that code or a catch-all boundary, else a SERVICE incident. Calls, their signature (method, request target, timestamp, Idempotency-Key, process id and body) and their errors (`HTTP_<status>`, `HTTP_ERROR`) are described under [process connectors](../reference/integrations.md#process-connectors). Connectors are managed under **Processes → Process instances → Connectors**, which keeps a connector's unit and base URL as created and generates its secret, shown once to copy into the other system; their origins must be listed in `BPMS_ALLOWED_ORIGINS`, or `BPMS_ALLOWED_PRIVATE_ORIGINS` for private addresses (see [configuration](../reference/configuration.md)): the connector page refuses another address, asking to have it allowed by the platform administrator.

## Requests

A task template is a request form:

- a person creates a task of the template, or receives one;
- the process starts on **Task · created** or **Task · received** limited to that template, and its `record.fields` holds the answers;
- the process works on the request with its own tasks, titled with the request's label, whose fields of the same keys come [pre-filled](#process-tasks) with the answers;
- at the end, **Update record** with the task action **Finish** (`done`) closes the request, and the requester is notified as for any finished task.

## Governance

An executable TO BE goes live as any process version: a **critical** process through a release with a pilot (test) stage and a production stage under an approved normal change; any other process when its owner adopts the version, which records a standard change. See [process lifecycle](process-catalog.md#process-lifecycle). Either way it waits until a task pool policy opens to self-claim, in the task unit, the pool of each role and capability the version gives tasks to (a task, the lane of a task template call, the performer of **Create task**): the cycle lists each closed pool with a link to its policy for whoever configures the pools of that unit.

Before it goes live, the version can be piloted with **test runs** (the **Test run** box on the [start page](#start-forms), or `test: true` in the API), which start the pilot version, else the version in force: a planned process starts only test instances of its pilot version, and a critical one only once that version is deployed on a test stage. Test instances are marked as such. Their user and manual tasks go to the real performers, as pilots run with real people, and the tasks and their notices are titled "Test · …"; their **Notify** actions resolve their recipients as a real run does but reach only their starter, their **Create task** and **Update record** actions create and move no records, they call no connector, start test instances of the processes they call, exchange messages only with other test instances, and are not counted by monitoring.

The owner and the unit of a process decide who operates its instances and whom the engine acts as (the owner creates the tasks of **Create task**, moves tasks for **Update record**, performs the tasks given to the **Process owner** and gets the incident notices, as does whoever executes processes in its unit). Once a process has a deployment they change only by its owner or whoever executes processes in its unit: the edit page disables the two fields for anyone else and the API answers 403. A process never deployed keeps changing them as before.

## Lifecycle effects

- A **suspended** or **retiring** process starts no new instances; running instances continue.
- A process cannot be **retired** while it has running instances.
- Each instance runs to its end on the deployment it started with, whatever version is adopted later.

The instance page's diagram marks, with a legend, the current steps, the steps and flows passed and, with a red outline and a "!" badge, the steps an open incident holds. [Operators](#who-sees-instance-data) (the process owner and whoever executes processes in its unit) cancel instances and settle incidents there: **Retry** enters the element again, **Resolve** ends that path, and a sentence under each open incident says what to do about its kind. While an open incident can be retried (its step waits; the path of a refused send went on, so that incident can only be resolved), **Correct a variable**, offered once on the page, sets one of the instance's variables before Retry: its name (letters, digits and underscores; never a reserved name), a [value](#values-and-expressions) worked out over the case data (`=1200` for a number, `{amount}` for a copy, other text as written) and a reason. Each is its own audit event, naming who did it: the cancellation with its reason, the retry, the resolution with its note as the reason, and the correction with the variable's name and its reason, its value reaching the trail only in the digest of the variables (see [monitoring](#monitoring)); so is a message accepted by a waiting instance, recorded by its name and never its payload. The reason of a cancellation or a correction and the note of a resolution are the operator's justification: the audit trail keeps them as written, where auditors read them, so they must not contain case or personal data. The incident's details keep a copy of the note only until the purge. The API lists incidents with `retryable`, true when Retry is offered, and takes a correction at `POST /api/v1/portfolio/processes/instances/<id>/correct/` with `name`, `value` and `reason`. An unexpected error in a step (a bug or a missing record) rolls that step back and opens an INTERNAL incident whose message says so in plain words, the error's type in its details and the error logged in full; the instance keeps running otherwise. Each incident notifies the process owner and whoever executes processes in the process unit, at most 50 people in all, after the step's changes are saved; a test run's, the owner and whoever started it.

## Who sees instance data

The data an instance holds (its variables, which copy record fields, task fields, message payloads and call answers, and the details of its incidents, such as a call's answer or the copy of a resolution note, whose original auditors read in the audit trail: see [lifecycle effects](#lifecycle-effects)) is shown only to its **operators**: the process owner and whoever executes processes in the process unit. Everyone who reads the process, readers and auditors included, sees the instance's state, version, reference, history and waits, and each incident's kind, message and state, with what to do about an open one. Operators also see an instance's title (the label of its record, else its reference) as the heading of its page and in the lists, the label of each record it waits for and the correlation key of each message it waits for; the others see its reference. The page shows operators each variable whole: a text as written, Yes or No, a dash for null, a number as the reader writes it, and a record or a list as JSON. A person performing a task sees only that task (see [who sees them](#process-tasks)): the instance's title in its title, the case data its documentation shows in its description, and its fields, which may start with the instance's values of their keys; the members of a pool see it so before taking it on. The message of an HTTP incident gives the status alone (`The call answered HTTP 404.`); the first 500 characters of the answer stay in its details.

The API follows the page. Instance lists and the response of a start carry no variables; an instance's own `GET` returns them as `variables` to operators and `null` to the others, and incident `details` are `{}` for the others (MCP reads through the same API). A service account acts on its own roles, not on its owner's: to start instances or send messages it needs the process execute permission itself, for example through the governance manager role. The processing queue masks message payloads and call answers (`payload`, `body`) on its job pages.

## Retention of finished instances

A daily purge clears the data of the instances that ended more than `BPMS_RETENTION_DAYS` days ago (365 by default, see [configuration](../reference/configuration.md)): their variables, the details of their incidents and the correlation keys of their waits. It also deletes the engine's finished jobs and its notices older than that, whatever the state of their instance: the jobs' payloads hold message payloads and call answers, and the notices are those of process tasks, notify actions, incidents and failing conditions. The instance with its state, reference and history, the incidents with their kind, message and state, and the audit trail (with the reason of each cancellation or correction and the note of each resolution) stay, and so do [process tasks](#process-tasks): they are work records, kept with their descriptions and fields as any task. A running instance keeps its variables however long it runs. The purge runs while the processes module is disabled too, and backups keep their own copies under their own retention.

A client's `Idempotency-Key` lives in its message job, so it is remembered for the same period: repeated later, the call is a new message. The jobs of a [date event](#record-events)'s start are what keep a record and date from starting twice while the daily job looks back seven days, so the period is at least 8 days. A failed job is deleted that long after it failed, so re-run failed jobs from the processing queue before.

## Monitoring

Each real instance is an observed execution of its process, keyed `itprocess:<process id>`, written by the engine in the same transaction as the move. Its stays are the user, manual and receive tasks, call activities, subprocesses and intermediate catch events; the responsible of a task stay is the task assignee. The execution is completed when the instance completes and cancelled when it is terminated or fails, with that end as its outcome. A monitoring write that fails is logged and never stops the engine.

The process page links to **Monitoring**, and the process appears under **Executable processes** in the monitoring panel next to the GovTIC workflows. Queues, stays, targets, late-work alerts (escalated to the process owner) and indicators prepared from observed executions work as for the [instrumented workflows](process-execution-monitoring.md). A process with open incidents in its real runs needs attention there, their count linking to those runs. Executions of an executable process cannot be corrected: the engine's tokens are the record.

The audit trail records each instance write with a keyed digest (`hmac-sha256:<hex>`: the HMAC-SHA256 of the JSON with sorted keys, keyed by `DJANGO_SECRET_KEY`) of the instance's variables and reference and of an incident's details instead of their values, and each write of a process task the same way for its description, its fields and the source data stored with it (its title stays in clear: it names the task in the history): it shows when they changed without keeping payloads, personal data or call answers, and nobody without the key can confirm a guess of a value. Rotating `DJANGO_SECRET_KEY` changes the digests once: unchanged values show one apparent change at the rotation, and the hash chain is unaffected (a repeated message `Idempotency-Key` still within the retention period is then refused with 422, as another message).

What the engine writes in its steps is the system's (origin worker, no user). The people involved stay named in their own audit events (start, cancellation, retry, resolution, correction) and in the records' own fields, such as the creator of a task.

## Limits of this version

- Messages are not buffered: a message that finds nothing waiting is refused.
- Instances cannot be suspended; only cancelled.
- Variables belong to the instance; there are no local variables of a subprocess or task.
- A record event missed while the observer failed is not replayed from the audit log, for starts and waits alike: use **Start for this record** to start one that was missed.
- A process task keeps the process owner of its creation: after an ownership transfer the former owner still sees the open tasks created before it, which the new owner sees only by executing processes in the process unit.
- Instances started before monitoring was enabled are not observed; maintenance does not rebuild executions from the tokens.
