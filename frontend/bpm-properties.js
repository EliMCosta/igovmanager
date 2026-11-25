// "Execution" properties of an executable process model (the govtic: moddle extension), set by choosing
// from lists and filling plain fields. Texts go through `translate`; the choice lists (people, roles,
// capabilities, task templates and their fields, units, processes and the messages they wait for,
// connectors, task actions, record events) come from the editor configuration. The server validates
// everything again when the model is submitted.
import { CheckboxEntry, Group, NumberFieldEntry, SelectEntry, TextAreaEntry, TextFieldEntry,
  isCheckboxEntryEdited, isTextFieldEntryEdited } from '@bpmn-io/properties-panel';
import { useState } from '@bpmn-io/properties-panel/preact/hooks';
import { jsx, jsxs } from '@bpmn-io/properties-panel/preact/jsx-runtime';
import { getBusinessObject, is, isAny } from 'bpmn-js/lib/util/ModelUtil';

const definitionOf = (element, type) => (getBusinessObject(element).eventDefinitions || []).find(d => is(d, type));
const processOf = bo => { while (bo && !is(bo, 'bpmn:Process')) bo = bo.$parent; return bo; };
// The options of a select, plus the current value when it is not one of them (a person no longer offered).
const listed = (options, value) => (options.some(option => option.value === value) ? options : [...options, { value, label: value }]);

const TEXT = 'Text; {name} inserts a value.';
const LINES = 'One name=value per line. Text is taken as written; {name} inserts a value; start with = to compute.';
const DUE = 'Days are working days (P3D is three working days, a week is five); months are calendar months.';
const TEMPLATE = 'task-template:';
const PREFIX = { user: 'user:', position: 'position:', role: 'role:', capability: 'capability:', expression: '=' };
const TIMERS = ['timeDuration', 'timeDate', 'timeCycle'];
const CYCLE = /^R(\d*)\/(.*\/)?([^/]*)$/;  // R<times>/[<start>/]<step>

// A duration is a number of one of the units offered ('#' stands for the number), or any other value as text.
const OTHER = 'other';
// Numbers are written at once: the library's number entry would write a debounced value later through
// the render that typed it, undoing a unit or a part of a cycle changed in between.
const AT_ONCE = write => write;
// Returns undefined when cleared, a bounded integer string when valid, or null when invalid (ignored).
const boundedInt = (value, min, max) => {
  if (value === undefined || value === null || String(value).trim() === '') return undefined;
  const num = Number(value);
  if (!Number.isInteger(num) || num < min || num > max) return null;
  return String(num);
};
const plain = (text, units) => {
  const match = /^(PT?)(\d+)([A-Z])$/.exec(text || '');
  const unit = match && `${match[1]}#${match[3]}`;
  return units.some(option => option.value === unit) ? [match[2], unit] : null;
};
// A record event (govtic:trigger) is a moment and its value: created, received, state:<field>:<value> or
// date:<field>:<days>; the moment of the last two is state:<field> or date:<field>.
const moment = trigger => {
  const [kind = '', field = '', ...value] = (trigger || '').split(':');
  return [field ? `${kind}:${field}` : kind, value.join(':')];
};
const MOMENTS = { created: 'Created', received: 'Received', delivered: 'Project delivery completed', milestone: 'Project milestone reached' };
// A responsibility's key from its name: lowercase letters, digits and underscores, starting with a letter.
const slug = text => (text || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase()
  .replace(/[^a-z0-9]+/g, '_').replace(/^[^a-z]+|_+$/g, '');
const RESPONSIBILITY = 'govtic:Responsibility';
// Every flow element and lane inside a process or subprocess, at any depth.
const descendants = container => [...(container?.flowElements || []), ...(container?.laneSets || []).flatMap(function lanes(set) {
  return (set.lanes || []).flatMap(lane => [lane, ...(lane.childLaneSet ? lanes(lane.childLaneSet) : [])]);
})].flatMap(item => [item, ...(is(item, 'bpmn:Lane') ? [] : descendants(item))]);

// A duration as a number and a unit, written as ISO 8601 (PT30M, PT4H, P3D, P2W, P6M); another value
// (an =expression, a {name}, a combined duration such as P1DT4H) is always shown as text: "Other value".
function Duration({ element, id, label, description, debounce, getValue, setValue, units, unitLabel }) {
  const [picked, pick] = useState({});  // the unit picked without a number, or OTHER, for this element
  const keep = unit => pick({ element, unit });
  const value = getValue();
  const parsed = plain(value, units);
  const chosen = picked.element === element ? picked.unit : undefined;
  const unit = parsed ? (chosen === OTHER ? OTHER : parsed[1]) : value ? OTHER : chosen || 'P#D';
  return jsxs('div', { children: [
    unit === OTHER
      ? jsx(TextFieldEntry, { element, id, label, debounce, getValue, setValue })
      : jsx(NumberFieldEntry, { element, id, label, debounce: AT_ONCE, min: 1, max: 3650, step: 1, getValue: () => parsed?.[0],
        setValue: number => {
          const valid = boundedInt(number, 1, 3650);
          if (valid === null) return;
          if (!valid) keep(unit);
          setValue(valid ? unit.replace('#', valid) : undefined);
        } }),
    jsx(SelectEntry, { element, id: `${id}-unit`, label: unitLabel, description, getOptions: () => units, getValue: () => unit,
      setValue: next => {
        keep(next);
        if (next !== OTHER && (parsed || value)) setValue(parsed ? next.replace('#', parsed[0]) : undefined);
      } }),
  ] });
}

// A button entry, such as "Remove unknown initial values".
const Action = ({ id, label, onClick, destructive = false }) => jsx('div', { class: 'bio-properties-panel-entry', 'data-entry-id': id,
  children: jsx('button', { type: 'button', class: destructive ? 'ui-button ui-button-destructive' : 'ui-button ui-button-secondary', onClick, children: label }) });
// A line of text, such as what a plain intermediate event needs to run.
const Note = ({ id, label }) => jsx('div', { class: 'bio-properties-panel-entry', 'data-entry-id': id,
  children: jsx('p', { class: 'bio-properties-panel-description', children: label }) });

export default function ExecutionProperties(propertiesPanel, translate, config, modeling, bpmnFactory, commandStack, debounceInput) {
  propertiesPanel.registerProvider(500, this);
  Object.assign(this, { translate, modeling, bpmnFactory, commandStack, debounceInput,
    choices: config.choices || {}, toBe: config.purpose === 'TO_BE' });
}
ExecutionProperties.$inject = ['propertiesPanel', 'translate', 'govticConfig', 'modeling', 'bpmnFactory', 'commandStack', 'debounceInput'];

ExecutionProperties.prototype.getGroups = function (element) {
  return groups => {
    const { translate: t, choices, modeling, bpmnFactory, commandStack, debounceInput: debounce } = this;
    const bo = getBusinessObject(element);
    const process = is(element, 'bpmn:Participant') ? bo.processRef : processOf(bo);
    const executable = !!process?.isExecutable;
    // Only a TO BE runs on the platform (approval refuses another executable model, which can be unchecked).
    const switchable = process && isAny(element, ['bpmn:Process', 'bpmn:Participant']) && (this.toBe || executable);
    if (!executable && !switchable) return groups;
    const update = (target, properties) => (target === bo ? modeling.updateProperties(element, properties)
      : commandStack.execute('element.updateModdleProperties', { element, moddleElement: target, properties }));

    // Bindings: how an entry reads and writes its value.
    const attr = name => ({ getValue: () => bo.get(`govtic:${name}`) || '',
      setValue: value => update(bo, { [`govtic:${name}`]: value || undefined }) });
    const extensions = (type, target = bo) => (target?.extensionElements?.values || []).filter(item => is(item, type));
    // The `target`'s extensions with its `type` ones replaced by `pairs` ([{ name, value }]); writeExtensions
    // writes them on the element, with `also` in the same command.
    const replaced = (type, pairs, target = bo) => {
      const values = [...(target.extensionElements?.values || []).filter(item => !is(item, type)),
        ...pairs.map(pair => bpmnFactory.create(type, pair))];
      const container = values.length ? bpmnFactory.create('bpmn:ExtensionElements', { values }) : undefined;
      if (container) { container.$parent = target; values.forEach(item => { item.$parent = container; }); }
      return container;
    };
    const writeExtensions = (type, pairs, also = {}) => update(bo, { ...also, extensionElements: replaced(type, pairs) });
    // The people chosen when the process starts: a task's or a lane's performer may name one.
    const responsibilities = extensions(RESPONSIBILITY, process);
    // One govtic:Param (or govtic:Preset) by name; an empty value removes it.
    const param = (name, type = 'govtic:Param') => ({
      getValue: () => extensions(type).find(item => item.name === name)?.value || '',
      setValue: value => {
        const pairs = extensions(type).map(item => ({ name: item.name, value: item.name === name ? value : item.value }));
        if (!pairs.some(pair => pair.name === name)) pairs.push({ name, value });
        writeExtensions(type, pairs.filter(pair => pair.name !== name || pair.value));
      } });
    // Every govtic:Param as one "name=value" per line.
    const lines = { component: TextAreaEntry, rows: 3, description: LINES,
      getValue: () => extensions('govtic:Param').map(item => `${item.name || ''}=${item.value || ''}`).join('\n'),
      setValue: text => writeExtensions('govtic:Param', (text || '').split('\n').filter(line => line.trim()).map(line => {
        const at = line.indexOf('=');
        return at < 0 ? { name: line.trim(), value: '' } : { name: line.slice(0, at).trim(), value: line.slice(at + 1).trim() };
      })) };
    const duration = (days, hours = true) => ({ component: Duration, unitLabel: t('Time unit'), units: [
      ...(hours ? [['PT#M', 'minutes'], ['PT#H', 'hours']] : []), ['P#D', days], ['P#W', 'weeks'], ['P#M', 'months'],
      [OTHER, 'Other value (advanced)']].map(([value, label]) => ({ value, label: t(label) })) });
    // A due time is a day: in working days, weeks or months.
    const due = { ...duration('working days', false), description: DUE };

    const entries = [];
    const options = (list, empty) => [{ value: '', label: t(empty) }, ...(list || []).map(([value, label]) => ({ value, label }))];
    // An entry: a text field, a select when `options` are given, or the given `component`; the library's
    // text, select, number and text area entries all count as edited when they hold a value.
    const add = (id, label, props = {}) => {
      const { options: list, component = list ? SelectEntry : TextFieldEntry } = props;
      entries.push({ id: `govtic-${id}`, label: t(label), debounce, component,
        isEdited: component === CheckboxEntry ? isCheckboxEntryEdited : isTextFieldEntryEdited,
        ...(list && { getOptions: () => listed(list, props.getValue()) }),
        ...props, description: props.description && t(props.description, props.words) });
    };
    // Who acts (a lane, a task, the `to` of notify and createTask): a kind, then the person, role,
    // capability or expression. A task's role is one whose holders carry out tasks; a notice's, any role.
    // A task's or a lane's may also name a responsibility (`bound`), which is its own kind.
    const performer = (id, label, binding, empty, roles = 'task_roles', bound = []) => {
      const value = binding.getValue();
      const kind = !value ? '' : value.startsWith('=') ? 'expression' : ['starter', 'owner'].includes(value) || value.startsWith('binding:') ? value : value.split(':')[0];
      add(id, label, { getValue: () => kind, setValue: chosen => binding.setValue(PREFIX[chosen] ?? chosen), options: [
        { value: '', label: t(empty) }, ...[['starter', 'Starter'], ['owner', 'Process owner'], ['user', 'User'], ['position', 'Position'], ['role', 'Role'],
          ['capability', 'Capability'], ['expression', 'Expression (advanced)']].map(([option, text]) => ({ value: option, label: t(text) })),
        ...bound.filter(item => item.key).map(item => ({ value: `binding:${item.key}`, label: t('Set when starting · {name}', { name: item.name || item.key }) }))] });
      const prefix = PREFIX[kind];
      if (!prefix) return;
      const part = { getValue: () => binding.getValue().slice(prefix.length), setValue: text => binding.setValue(prefix + (text || '')) };
      if (kind === 'expression') add(`${id}-expression`, 'Expression', { ...part, description: 'An expression giving the user id.' });
      else add(`${id}-${kind}`, { user: 'Person', position: 'Position', role: 'Role', capability: 'Capability' }[kind],
        { ...part, options: options(choices[{ user: 'users', position: 'positions', role: roles, capability: 'capabilities' }[kind]], 'Choose') });
    };

    if (switchable) {
      add('executable', 'Run on the platform', { component: CheckboxEntry, description: 'The platform runs this process once the model is approved.',
        getValue: () => !!process.isExecutable, setValue: value => update(process, { isExecutable: value }) });
    }
    let presets = [], separation = [];
    if (executable) {
      if (isAny(element, ['bpmn:UserTask', 'bpmn:ManualTask', 'bpmn:Lane'])) {
        performer('performer', 'Performer', attr('performer'), is(element, 'bpmn:Lane') ? 'None' : 'Inherit from lane', 'task_roles', responsibilities);
        add('unit', 'Unit', { ...attr('unit'), options: options(choices.units, 'Process unit') });
      }
      if (is(element, 'bpmn:UserTask')) {
        // The initial values fill the template's fields: another template clears them.
        add('template', 'Task template', { ...attr('template'), options: options(choices.templates, 'None'),
          setValue: value => writeExtensions('govtic:Preset', [], { 'govtic:template': value || undefined, 'govtic:decision': undefined }) });
      }
      const fields = choices.fields?.[bo.get('govtic:template')] || [];
      if (isAny(element, ['bpmn:UserTask', 'bpmn:ManualTask'])) {
        add('due', 'Due in', { ...attr('dueIn'), ...due });
        add('duration', 'Planned duration (working days)', { component: NumberFieldEntry, debounce: AT_ONCE, min: 1, max: 3650, step: 1,
          getValue: () => { const raw = bo.get('govtic:duration'); return raw !== undefined && raw !== '' ? Number(raw) : undefined; },
          setValue: days => { const valid = boundedInt(days, 1, 3650); if (valid !== null) update(bo, { 'govtic:duration': valid }); } });
        // The choice field whose value is the step's outcome; one left by a manual task's copy is shown to clear.
        if (is(element, 'bpmn:UserTask') || bo.get('govtic:decision')) {
          add('decision', 'Decision field', { ...attr('decision'),
            options: options(fields.filter(([, , type]) => type === 'CHOICE').map(([key, label]) => [key, label]), 'None') });
        }
        add('evidence', 'Evidence required', { component: CheckboxEntry, getValue: () => !!bo.get('govtic:evidenceRequired'),
          setValue: value => update(bo, { 'govtic:evidenceRequired': value || undefined }) });
        // The other user and manual tasks of the process, and any element the value still names.
        const others = descendants(process).filter(item => item !== bo && isAny(item, ['bpmn:UserTask', 'bpmn:ManualTask']))
          .map(item => [item.id, item.name ? `${item.name} (${item.id})` : item.id]);
        const separate = () => (bo.get('govtic:separateFrom') || '').split(',').map(id => id.trim()).filter(Boolean);
        for (const id of separate()) if (!others.some(([other]) => other === id)) others.push([id, id]);
        const start = entries.length;
        for (const [id, label] of others) {
          // The elements' own names, not translated.
          add(`separate-${id}`, '', { component: CheckboxEntry, label, getValue: () => separate().includes(id),
            setValue: on => update(bo, { 'govtic:separateFrom': [...separate().filter(other => other !== id), ...(on ? [id] : [])].join(',') || undefined }) });
        }
        separation = entries.splice(start);
      }
      if (is(element, 'bpmn:UserTask')) {
        const start = entries.length;
        for (const [key, label, type, values] of fields) {
          // The template's own field labels, not translated.
          add(`preset-${key}`, '', { ...param(key, 'govtic:Preset'), label, ...(type === 'CHOICE'
            ? { options: options(values.map(option => [option, option]), 'None') } : type === 'TEXT' ? { description: TEXT } : {}) });
        }
        presets = entries.splice(start);
        // Values of fields the template no longer has active stay in the model, which approval refuses.
        const known = new Set(fields.map(([key]) => key));
        const kept = extensions('govtic:Preset').filter(item => known.has(item.name)).map(({ name, value }) => ({ name, value }));
        if (kept.length < extensions('govtic:Preset').length) {
          presets.push({ id: 'govtic-preset-unknown', component: Action, label: t('Remove unknown initial values'), destructive: true,
            onClick: () => writeExtensions('govtic:Preset', kept) });
        }
      }
      const action = is(element, 'bpmn:ServiceTask') && bo.get('govtic:action');
      if (is(element, 'bpmn:ServiceTask')) {
        // Another action's parameters and result variable go with the action: hidden, they would still fail
        // the approval or show in what the process will do.
        add('action', 'Action', { ...attr('action'), options: options(
          [['set', t('Set variables')], ['notify', t('Notify')], ['createTask', t('Create task')], ['updateRecord', t('Update record')], ['http', t('HTTP call')],
            ['markMilestoneDone', t('Mark milestone done')], ['acceptReleaseDelivery', t('Accept release delivery')]], 'Choose'),
          setValue: value => writeExtensions('govtic:Param', [], { 'govtic:action': value || undefined, 'govtic:result': undefined }) });
      }
      if (action === 'set') add('params', 'Variables', lines);
      if (action === 'notify') {
        performer('to', 'Recipient', param('to'), 'Choose', 'roles');
        add('title', 'Title', { ...param('title'), description: TEXT });
        add('message', 'Message', { ...param('message'), description: TEXT });
      }
      if (action === 'createTask') {
        add('title', 'Title', { ...param('title'), description: TEXT });
        performer('to', 'Performer', param('to'), 'Choose');
        add('task-template', 'Task template', { ...param('template'), options: options(choices.templates, 'None') });
        add('task-unit', 'Unit', { ...param('unit'), options: options(choices.units, 'Process unit') });
        add('due', 'Due in', { ...param('due_in'), ...due });
        add('description', 'Description', { ...param('description'), description: TEXT });
        add('result', 'Result variable', attr('result'));  // the new task's id, which a wait's Record names
      }
      if (action === 'updateRecord') {
        add('task-action', 'Task action', { ...param('action'), options: options(choices.task_actions, 'Choose') });
        add('justification', 'Justification', { ...param('justification'), description: TEXT });
      }
      // A module action runs as whoever performed a user or manual task of the process, with that person's rights.
      if (action === 'markMilestoneDone' || action === 'acceptReleaseDelivery') {
        const steps = descendants(process).filter(item => isAny(item, ['bpmn:UserTask', 'bpmn:ManualTask']))
          .map(item => [item.id, item.name ? `${item.name} (${item.id})` : item.id]);  // their own names
        add('performed-by', 'Performed by', { ...param('performedBy'), options: options(steps, 'Choose'),
          description: 'The action runs as the person who performed this step, with that person\'s own permissions.' });
      }
      if (action === 'markMilestoneDone') {
        add('milestone', 'Milestone', { ...param('milestone'), description: "The milestone's title in the project; {name} inserts a value." });
        add('justification', 'Justification', { ...param('justification'), description: TEXT });
      }
      if (action === 'acceptReleaseDelivery') {
        add('release-delivery', 'Release delivery', { ...param('delivery'),
          description: 'The release delivery id; empty means the one of the project delivery the process works under.' });
        add('notes', 'Acceptance notes', { ...param('notes'), description: TEXT });
      }
      // A throw event sends only with a message; a plain one runs nothing, which approval refuses.
      const throws = is(element, 'bpmn:IntermediateThrowEvent');
      if (throws && !bo.eventDefinitions?.length) {
        entries.push({ id: 'govtic-plain-event', component: Note, label: t('A plain intermediate event can\'t run on the platform: under Change element, choose one that sends a message or that waits for a message, a time or a record event.') });
      }
      const sends = is(element, 'bpmn:SendTask') || (throws && !!definitionOf(element, 'bpmn:MessageEventDefinition'));
      if (sends) {
        add('target', 'Target process', { ...attr('targetProcess'), options: options(choices.processes, 'None') });
        // The messages the target waits for; free text for a connector or a target not deployed yet.
        const names = choices.messages?.[bo.get('govtic:targetProcess')] || [];
        add('message', 'Message', { ...attr('message'), description: 'The message the target process waits for.',
          ...(names.length && { options: options(names.map(name => [name, name]), 'Choose') }) });
        groups = groups.filter(group => group.id !== 'message');  // a throw event's library Message group
      }
      if (sends || action === 'http') add('connector', 'Connector', { ...attr('connector'), options: options(choices.connectors, sends ? 'None' : 'Choose') });
      if (action === 'http') {
        add('method', 'Method', { ...attr('method'), getValue: () => bo.get('govtic:method') || 'POST',
          options: ['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].map(method => ({ value: method, label: method })) });
        add('path', 'Path', attr('path'));
        add('result', 'Result variable', attr('result'));
        add('params', 'Request body', lines);
      }
      if (sends) add('params', 'Parameters', lines);
      if (is(element, 'bpmn:CallActivity')) {
        const templates = (choices.templates || []).map(([id, name]) => [`${TEMPLATE}${id}`, t('Task template · {name}', { name })]);
        add('called', 'Calls', { options: options([...(choices.processes || []), ...templates], 'Choose'),
          getValue: () => bo.calledElement || '',
          // A task template takes no parameters or result.
          setValue: value => ((value || '').startsWith(TEMPLATE)
            ? writeExtensions('govtic:Param', [], { calledElement: value, 'govtic:result': undefined })
            : update(bo, { calledElement: value || undefined })) });
        if (bo.calledElement && !bo.calledElement.startsWith(TEMPLATE)) {
          add('params', 'Parameters', lines);
          add('result', 'Result variable', attr('result'));
        }
      }
      // A start event takes no correlation: nothing is waiting for its message yet.
      if (!is(element, 'bpmn:StartEvent')
        && (isAny(element, ['bpmn:SendTask', 'bpmn:ReceiveTask']) || definitionOf(element, 'bpmn:MessageEventDefinition'))) {
        add('correlation', 'Correlation', { ...attr('correlation'), description: 'An expression matching the message to this process instance.' });
      }
      // Record events: a top-level start event (none or conditional) starts on a record type, else by a person
      // or the API; a conditional catch or boundary event waits for one.
      const conditional = definitionOf(element, 'bpmn:ConditionalEventDefinition');
      const starts = is(element, 'bpmn:StartEvent') && is(bo.$parent, 'bpmn:Process') && (conditional || !bo.eventDefinitions?.length);
      const waits = conditional && isAny(element, ['bpmn:IntermediateCatchEvent', 'bpmn:BoundaryEvent']);
      const type = bo.get('govtic:objectType');
      const types = choices.events?.types || {};
      const typeOptions = Object.entries(types).map(([name, { label }]) => [name, label]);
      if (starts) {
        // A record type makes it a conditional start, which the diagram marks; a person or the API, a plain one.
        // A conditional start without a type (from the palette) asks for one.
        add('starts-on', 'Starts on', { getValue: () => type || '', options: options(typeOptions, conditional && !type ? 'Choose' : 'A person or the API'),
          setValue: chosen => {
            const definition = chosen && !conditional && bpmnFactory.create('bpmn:ConditionalEventDefinition');
            if (definition) definition.$parent = bo;
            // A record event takes no form.
            modeling.updateProperties(element, { 'govtic:objectType': chosen || undefined, 'govtic:trigger': undefined, 'govtic:filter': undefined,
              ...(!chosen ? { eventDefinitions: [] } : { 'govtic:template': undefined, ...(definition && { eventDefinitions: [definition] }) }) });
          } });
      }
      // A start by a person or the API may take a task template as its form, whose fields its start page asks for.
      // One that the replace menu or a copy leaves on another start event is shown, so it can be cleared.
      const form = bo.get('govtic:template');
      if (starts && !conditional) add('form', 'Start form', { ...attr('template'), options: options(choices.templates, 'None') });
      else if (is(element, 'bpmn:StartEvent') && form) {
        add('form', 'Start form', { getValue: () => form, options: options((choices.templates || []).filter(([id]) => id === form), 'None'),
          description: 'Only a start by a person or the API takes a form.', setValue: () => update(bo, { 'govtic:template': undefined }) });
      }
      if (waits) {
        add('object-type', 'Record type', { getValue: () => type || '', options: options(typeOptions, 'Choose'),
          setValue: chosen => update(bo, { 'govtic:objectType': chosen || undefined, 'govtic:trigger': undefined }) });
      } else if (type && !starts) {
        // Kept by the replace menu or a copy from a record event, which approval refuses: offered to clear.
        add('object-type', 'Record type', { getValue: () => type, options: options(typeOptions.filter(([name]) => name === type), 'None'),
          description: 'Only record events take a record type.',
          setValue: () => update(bo, { 'govtic:objectType': undefined, 'govtic:trigger': undefined, 'govtic:filter': undefined }) });
      }
      const catalog = conditional && (starts || waits) && types[type];
      if (catalog) {
        // The moments a start (or a wait: no creation, date or project moment) may name, then the value of a state or date.
        const [event, value] = moment(bo.get('govtic:trigger'));
        const write = (chosen, next = '') => update(bo, { 'govtic:trigger': !chosen ? undefined : chosen.includes(':') ? `${chosen}:${next}` : chosen });
        add('event', 'Event', { getValue: () => event, setValue: chosen => write(chosen), options: options([
          ...catalog.moments.filter(name => starts || name === 'received').map(name => [name, t(MOMENTS[name] || name)]),
          ...Object.entries(catalog.states).map(([name, state]) => [`state:${name}`, t('{field} becomes', { field: state.label })]),
          ...(starts ? Object.entries(catalog.dates).map(([name, label]) => [`date:${name}`, t('{field} — days before/after', { field: label })]) : []),
        ], 'Choose') });
        const [kind, field] = event.split(':');
        const offset = days => (days < 0 ? t(days === -1 ? '1 day before' : '{days} days before', { days: -days })
          : days > 0 ? t(days === 1 ? '1 day after' : '{days} days after', { days }) : t('On the day'));
        const values = kind === 'state' ? catalog.states[field]?.values
          : kind === 'date' && starts && field in catalog.dates ? (choices.events.offsets || []).map(days => [String(days), offset(days)]) : null;
        if (values) add('event-value', 'Value', { getValue: () => value, setValue: next => write(event, next), options: options(values, 'Choose') });
        if (starts && type === 'work.task') add('filter', 'Task template', { ...attr('filter'), options: options(choices.templates, 'Any') });
        if (waits) {
          add('record', 'Record', { ...attr('correlation'),
            description: "The variable holding the record id, e.g. the result of Create task; empty means this instance's record." });
        }
      }
      // A sequence flow's condition, or a conditional event's. A default flow takes none; neither do the
      // flows of parallel and event-based gateways.
      const source = bo.sourceRef;
      if ((is(element, 'bpmn:SequenceFlow') && source?.default !== bo && !isAny(source, ['bpmn:ParallelGateway', 'bpmn:EventBasedGateway']))
        || conditional) {
        const target = conditional || bo;
        const key = conditional ? 'condition' : 'conditionExpression';
        const example = conditional && types[type]?.example;  // on the record type's own fields
        add('condition', conditional ? 'Condition (optional)' : 'Condition expression', {
          description: !conditional ? 'For example: amount > 1000 and status == "open"' : example && 'For example: {example}',
          words: { example },
          getValue: () => target.get(key)?.body || '',
          setValue: value => update(target, { [key]: value ? bpmnFactory.create('bpmn:FormalExpression', { body: value }) : undefined }) });
      }
      // Timers write standard BPMN, as the library's Timer group (which these entries replace) does.
      const timer = definitionOf(element, 'bpmn:TimerEventDefinition');
      if (timer) {
        const kind = TIMERS.find(key => timer.get(key));
        add('timer', 'When', { getValue: () => kind || '', options: options(
          [['timeDuration', t('After a duration')], ['timeDate', t('On a date')], ['timeCycle', t('Repeat every')]], 'Choose'),
          setValue: chosen => {
            const expression = chosen && bpmnFactory.create('bpmn:FormalExpression', {});
            if (expression) expression.$parent = timer;
            update(timer, { timeDuration: undefined, timeDate: undefined, timeCycle: undefined, ...(chosen && { [chosen]: expression }) });
          } });
        // Bound to this kind's expression: a text written late (flushed when the kind changed) lands on it.
        const expression = kind && timer.get(kind);
        const body = { getValue: () => expression?.body || '', setValue: value => update(expression, { body: value || undefined }) };
        if (kind === 'timeDuration') add('timer-duration', 'Wait for', { ...body, ...duration('days') });
        if (kind === 'timeDate') {
          add('timer-date', 'Date', { ...body, description: 'For example 2026-11-01 or 2026-11-01T09:00:00Z (with a time zone), or a {name} holding a date.' });
        }
        // [times, start, step] of R<times>/[<start>/]<step>.
        const cycle = () => { const [, times = '', start = '', step = ''] = CYCLE.exec(body.getValue()) || []; return [times, start.slice(0, -1), step]; };
        if (kind === 'timeCycle' && body.getValue() && !CYCLE.test(body.getValue())) add('timer-cycle', 'Every', body);  // a whole value
        else if (kind === 'timeCycle') {
          // Each part is read again when written, as the others may have changed since this render.
          const write = (index, part) => {
            const parts = cycle();
            parts[index] = part ?? '';
            const [times, start, step] = parts;
            body.setValue(`R${times}/${start ? `${start}/` : ''}${step}`);
          };
          add('timer-cycle', 'Every', { ...duration('days'), getValue: () => cycle()[2], setValue: step => write(2, step) });
          add('timer-times', 'Times', { component: NumberFieldEntry, debounce: AT_ONCE, min: 1, max: 1000, step: 1, description: 'From 1 to 1,000 repetitions.',
            getValue: () => (cycle()[0] ? Number(cycle()[0]) : undefined),
            setValue: times => { const valid = boundedInt(times, 1, 1000); if (valid !== null) write(0, valid ?? ''); } });
          add('timer-start', 'Starting', { getValue: () => cycle()[1], setValue: start => write(1, (start || '').trim()),
            description: 'Optional: when the repetitions start, such as 2026-11-01 or 2026-11-01T09:00:00Z (with a time zone).' });
        }
        groups = groups.filter(group => group.id !== 'timer');
      }
    }
    let starting = [];
    if (executable && isAny(element, ['bpmn:Process', 'bpmn:Participant'])) {
      // The working days kept between the end of the steps and the target date of the record it runs for.
      add('margin', 'Safety margin (working days)', { component: NumberFieldEntry, debounce: AT_ONCE, min: 0, max: 3650, step: 1,
        description: 'Working days kept between the end of the steps and the target date of the record the process runs for.',
        getValue: () => { const raw = process.get('govtic:safetyMargin'); return raw !== undefined && raw !== '' ? Number(raw) : undefined; },
        setValue: days => { const valid = boundedInt(days, 0, 3650); if (valid !== null) update(process, { 'govtic:safetyMargin': valid }); } });
      // Each responsibility: a name, its key (from the name until edited) and an optional default pool.
      const start = entries.length;
      const own = item => Object.fromEntries(['key', 'name', 'default'].map(name => [name, item.get(name)]).filter(([, value]) => value));
      // One undoable command: the changes, and the task and lane performers set to the responsibility `key`
      // following it to `next` (none when it is removed), so no performer names a key the process lost.
      const change = (target, properties) => ({ cmd: 'element.updateModdleProperties', context: { element, moddleElement: target, properties } });
      const run = (changes, key, next) => commandStack.execute('properties-panel.multi-command-executor', [...changes,
        ...(key && key !== next ? descendants(process).filter(item => item.get('govtic:performer') === `binding:${key}`)
          .map(item => change(item, { 'govtic:performer': next ? `binding:${next}` : undefined })) : [])]);
      const write = (list, key) => run([change(process, { extensionElements: replaced(RESPONSIBILITY, list, process) })], key);
      // A key cleared while being retyped leaves the performers as they are; approval names any that lost theirs.
      const rekey = (item, properties) => run([change(item, properties)], item.key, properties.key || item.key);
      const pools = options([
        ...(choices.task_roles || []).map(([id, name]) => [`role:${id}`, `${t('Role')} · ${name}`]),
        ...(choices.capabilities || []).map(([code, name]) => [`capability:${code}`, `${t('Capability')} · ${name}`])], 'None');
      entries.push({ id: 'govtic-responsibilities-help', component: Note, label: t('People chosen by whoever starts the process, e.g. Executor, Reviewer.') });
      responsibilities.forEach((item, index) => {
        const id = `responsibility-${index}`;
        // Each item's entries name it, so that its fields and button can be told apart.
        const words = { name: item.name || item.key || index + 1 };
        add(`${id}-name`, '', { label: t('Responsibility {number}', { number: index + 1 }), getValue: () => item.name || '',
          setValue: name => rekey(item, { name: name || undefined,
            ...((!item.key || item.key === slug(item.name)) && slug(name) && { key: slug(name) }) }) });
        add(`${id}-key`, '', { label: t('Key · {name}', words), getValue: () => item.key || '', setValue: key => rekey(item, { key: key || undefined }),
          description: 'Lowercase letters, digits and underscores, starting with a letter.' });
        add(`${id}-default`, '', { label: t('Default pool · {name}', words), getValue: () => item.default || '',
          setValue: pool => update(item, { default: pool || undefined }), options: pools });
        entries.push({ id: `govtic-${id}-remove`, component: Action, label: t('Remove responsibility · {name}', words), destructive: true,
          onClick: () => write(responsibilities.filter(other => other !== item).map(own), item.key) });
      });
      entries.push({ id: 'govtic-responsibility-add', component: Action, label: t('Add responsibility'),
        onClick: () => write([...responsibilities.map(own), {}]) });
      starting = entries.splice(start);
    }
    const group = (id, label, items) => items.length && { id, label: t(label), component: Group, entries: items, shouldOpen: true };
    return [group('govtic-execution', 'Execution', entries), group('govtic-starting', 'Set when starting', starting),
      group('govtic-separation', 'Must be someone other than who performed', separation),
      group('govtic-presets', 'Initial values', presets), ...groups].filter(Boolean);
  };
};
