// "Execution" properties of an executable process model (the govtic: moddle extension), set by choosing
// from lists and filling plain fields. Texts go through `translate`; the choice lists (people, roles,
// capabilities, task templates and their fields, units, processes and the messages they wait for,
// connectors, task actions) come from the editor configuration. The server validates everything again
// when the model is submitted.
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
const PREFIX = { user: 'user:', role: 'role:', capability: 'capability:', expression: '=' };
const TIMERS = ['timeDuration', 'timeDate', 'timeCycle'];
const CYCLE = /^R(\d*)\/(.*\/)?([^/]*)$/;  // R<times>/[<start>/]<step>

// A duration is a number of one of these units ('#' stands for the number), or any other value as text.
const UNITS = ['PT#M', 'PT#H', 'P#D', 'P#W', 'P#M'];
const OTHER = 'other';
// Numbers are written at once: the library's number entry would write a debounced value later through
// the render that typed it, undoing a unit or a part of a cycle changed in between.
const AT_ONCE = write => write;
const plain = text => {
  const match = /^(PT?)(\d+)([A-Z])$/.exec(text || '');
  const unit = match && `${match[1]}#${match[3]}`;
  return UNITS.includes(unit) ? [match[2], unit] : null;
};

// A duration as a number and a unit, written as ISO 8601 (PT30M, PT4H, P3D, P2W, P6M); another value
// (an =expression, a {name}, a combined duration such as P1DT4H) is always shown as text: "Other value".
function Duration({ element, id, label, description, debounce, getValue, setValue, units, unitLabel }) {
  const [picked, pick] = useState({});  // the unit picked without a number, or OTHER, for this element
  const keep = unit => pick({ element, unit });
  const value = getValue();
  const parsed = plain(value);
  const chosen = picked.element === element ? picked.unit : undefined;
  const unit = parsed ? (chosen === OTHER ? OTHER : parsed[1]) : value ? OTHER : chosen || 'P#D';
  return jsxs('div', { children: [
    unit === OTHER
      ? jsx(TextFieldEntry, { element, id, label, debounce, getValue, setValue })
      : jsx(NumberFieldEntry, { element, id, label, debounce: AT_ONCE, min: 1, step: 1, getValue: () => parsed?.[0],
        setValue: number => { if (!number) keep(unit); setValue(number ? unit.replace('#', number) : undefined); } }),
    jsx(SelectEntry, { element, id: `${id}-unit`, label: unitLabel, description, getOptions: () => units, getValue: () => unit,
      setValue: next => {
        keep(next);
        if (next !== OTHER && (parsed || value)) setValue(parsed ? next.replace('#', parsed[0]) : undefined);
      } }),
  ] });
}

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
    const extensions = type => (bo.extensionElements?.values || []).filter(item => is(item, type));
    // Replaces the element's `type` extensions with `pairs` ([{ name, value }]), with `also` in the same command.
    const writeExtensions = (type, pairs, also = {}) => {
      const values = [...(bo.extensionElements?.values || []).filter(item => !is(item, type)),
        ...pairs.map(pair => bpmnFactory.create(type, pair))];
      const container = values.length ? bpmnFactory.create('bpmn:ExtensionElements', { values }) : undefined;
      if (container) { container.$parent = bo; values.forEach(item => { item.$parent = container; }); }
      modeling.updateProperties(element, { ...also, extensionElements: container });
    };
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
    const duration = days => ({ component: Duration, unitLabel: t('Time unit'), units: [['PT#M', 'minutes'], ['PT#H', 'hours'],
      ['P#D', days], ['P#W', 'weeks'], ['P#M', 'months'], [OTHER, 'Other value (advanced)']].map(([value, label]) => ({ value, label: t(label) })) });

    const entries = [];
    const options = (list, empty) => [{ value: '', label: t(empty) }, ...(list || []).map(([value, label]) => ({ value, label }))];
    // An entry: a text field, a select when `options` are given, or the given `component`; the library's
    // text, select, number and text area entries all count as edited when they hold a value.
    const add = (id, label, props = {}) => {
      const { options: list, component = list ? SelectEntry : TextFieldEntry } = props;
      entries.push({ id: `govtic-${id}`, label: t(label), debounce, component,
        isEdited: component === CheckboxEntry ? isCheckboxEntryEdited : isTextFieldEntryEdited,
        ...(list && { getOptions: () => listed(list, props.getValue()) }),
        ...props, description: props.description && t(props.description) });
    };
    // Who acts (a lane, a task, the `to` of notify and createTask): a kind, then the person, role,
    // capability or expression.
    const performer = (id, label, binding, empty) => {
      const value = binding.getValue();
      const kind = !value ? '' : value.startsWith('=') ? 'expression' : ['starter', 'owner'].includes(value) ? value : value.split(':')[0];
      add(id, label, { getValue: () => kind, setValue: chosen => binding.setValue(PREFIX[chosen] ?? chosen), options: [
        { value: '', label: t(empty) }, ...[['starter', 'Starter'], ['owner', 'Process owner'], ['user', 'User'], ['role', 'Role'],
          ['capability', 'Capability'], ['expression', 'Expression (advanced)']].map(([option, text]) => ({ value: option, label: t(text) }))] });
      const prefix = PREFIX[kind];
      if (!prefix) return;
      const part = { getValue: () => binding.getValue().slice(prefix.length), setValue: text => binding.setValue(prefix + (text || '')) };
      if (kind === 'expression') add(`${id}-expression`, 'Expression', { ...part, description: 'An expression giving the user id.' });
      else add(`${id}-${kind}`, { user: 'Person', role: 'Role', capability: 'Capability' }[kind],
        { ...part, options: options(choices[{ user: 'users', role: 'roles', capability: 'capabilities' }[kind]], 'Choose') });
    };

    if (switchable) {
      add('executable', 'Run on the platform', { component: CheckboxEntry, description: 'The platform runs this process once the model is approved.',
        getValue: () => !!process.isExecutable, setValue: value => update(process, { isExecutable: value }) });
    }
    let presets = [];
    if (executable) {
      if (isAny(element, ['bpmn:UserTask', 'bpmn:ManualTask', 'bpmn:Lane'])) {
        performer('performer', 'Performer', attr('performer'), is(element, 'bpmn:Lane') ? 'None' : 'Inherit from lane');
        add('unit', 'Unit', { ...attr('unit'), options: options(choices.units, 'Process unit') });
      }
      if (is(element, 'bpmn:UserTask')) {
        // The initial values fill the template's fields: another template clears them.
        add('template', 'Task template', { ...attr('template'), options: options(choices.templates, 'None'),
          setValue: value => writeExtensions('govtic:Preset', [], { 'govtic:template': value || undefined }) });
      }
      if (isAny(element, ['bpmn:UserTask', 'bpmn:ManualTask'])) add('due', 'Due in', { ...attr('dueIn'), ...duration('working days'), description: DUE });
      if (is(element, 'bpmn:UserTask')) {
        const start = entries.length;
        for (const [key, label, type, values] of choices.fields?.[bo.get('govtic:template')] || []) {
          // The template's own field labels, not translated.
          add(`preset-${key}`, '', { ...param(key, 'govtic:Preset'), label, ...(type === 'CHOICE'
            ? { options: options(values.map(option => [option, option]), 'None') } : type === 'TEXT' ? { description: TEXT } : {}) });
        }
        presets = entries.splice(start);
      }
      const action = is(element, 'bpmn:ServiceTask') && bo.get('govtic:action');
      if (is(element, 'bpmn:ServiceTask')) {
        add('action', 'Action', { ...attr('action'), options: options(
          [['set', t('Set variables')], ['notify', t('Notify')], ['createTask', t('Create task')], ['updateRecord', t('Update record')], ['http', t('HTTP call')]], 'Choose') });
      }
      if (action === 'set') add('params', 'Variables', lines);
      if (action === 'notify') {
        performer('to', 'Recipient', param('to'), 'Choose');
        add('title', 'Title', { ...param('title'), description: TEXT });
        add('message', 'Message', { ...param('message'), description: TEXT });
      }
      if (action === 'createTask') {
        add('title', 'Title', { ...param('title'), description: TEXT });
        performer('to', 'Performer', param('to'), 'Choose');
        add('task-template', 'Task template', { ...param('template'), options: options(choices.templates, 'None') });
        add('task-unit', 'Unit', { ...param('unit'), options: options(choices.units, 'Process unit') });
        add('due', 'Due in', { ...param('due_in'), ...duration('working days'), description: DUE });
        add('description', 'Description', { ...param('description'), description: TEXT });
      }
      if (action === 'updateRecord') {
        add('task-action', 'Task action', { ...param('action'), options: options(choices.task_actions, 'Choose') });
        add('justification', 'Justification', { ...param('justification'), description: TEXT });
      }
      const sends = isAny(element, ['bpmn:SendTask', 'bpmn:IntermediateThrowEvent']);
      if (sends) {
        add('target', 'Target process', { ...attr('targetProcess'), options: options(choices.processes, 'None') });
        // The messages the target waits for; free text for a connector or a target not deployed yet.
        const names = choices.messages?.[bo.get('govtic:targetProcess')] || [];
        add('message', 'Message', { ...attr('message'), description: 'The message the target process waits for.',
          ...(names.length && { options: options(names.map(name => [name, name]), 'Choose') }) });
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
      if (is(element, 'bpmn:StartEvent') && is(bo.$parent, 'bpmn:Process')) {
        add('trigger', 'Start trigger', { ...attr('trigger'), options: options(
          [['task.created', t('Task created')], ['record.created', t('Record created')], ['record.updated', t('Record updated')]], 'None') });
        const trigger = bo.get('govtic:trigger') || '';
        if (trigger.startsWith('record.')) {
          add('object-type', 'Record type', { ...attr('objectType'), options: options(
            [['work.task', t('Task')], ['work.project', t('Project')], ['governance.changeassessment', t('Change')], ['governance.contract', t('Contract')]], 'Choose') });
        }
        if (trigger === 'task.created') add('filter', 'Task template', { ...attr('filter'), options: options(choices.templates, 'Any') });
      }
      // A sequence flow's condition, or a conditional event's. A default flow takes none; neither do the
      // flows of parallel and event-based gateways.
      const source = bo.sourceRef;
      const conditional = definitionOf(element, 'bpmn:ConditionalEventDefinition');
      if ((is(element, 'bpmn:SequenceFlow') && source?.default !== bo && !isAny(source, ['bpmn:ParallelGateway', 'bpmn:EventBasedGateway']))
        || conditional) {
        const target = conditional || bo;
        const key = conditional ? 'condition' : 'conditionExpression';
        add('condition', 'Condition expression', { description: 'For example: amount > 1000 and status == "open"',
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
        const cycle = () => CYCLE.exec(body.getValue()) || [];
        if (kind === 'timeCycle' && body.getValue() && !CYCLE.test(body.getValue())) add('timer-cycle', 'Every', body);  // a whole value
        else if (kind === 'timeCycle') {
          // Each part is read again when written, as the other may have changed since this render.
          const write = (times, step) => body.setValue(`R${times ?? ''}/${cycle()[2] || ''}${step || ''}`);
          add('timer-cycle', 'Every', { ...duration('days'), getValue: () => cycle()[3] || '', setValue: step => write(cycle()[1], step) });
          add('timer-times', 'Times', { component: NumberFieldEntry, debounce: AT_ONCE, min: 1, max: 1000, step: 1, description: 'From 1 to 1,000 repetitions.',
            getValue: () => (cycle()[1] ? Number(cycle()[1]) : undefined), setValue: times => write(times, cycle()[3]) });
        }
        groups = groups.filter(group => group.id !== 'timer');
      }
    }
    const group = (id, label, items) => items.length && { id, label: t(label), component: Group, entries: items, shouldOpen: true };
    return [group('govtic-execution', 'Execution', entries), group('govtic-presets', 'Initial values', presets), ...groups].filter(Boolean);
  };
};
