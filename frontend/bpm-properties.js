// "Execution" properties of an executable process model (the govtic: moddle extension). Texts go
// through `translate`; the choice lists (roles, capabilities, templates, units, processes) come
// from the editor configuration. The server validates everything again when the model is submitted.
import { Group, SelectEntry, TextAreaEntry, TextFieldEntry,
  isSelectEntryEdited, isTextAreaEntryEdited, isTextFieldEntryEdited } from '@bpmn-io/properties-panel';
import { useService } from 'bpmn-js-properties-panel';
import { getBusinessObject, is, isAny } from 'bpmn-js/lib/util/ModelUtil';

const read = (element, name) => getBusinessObject(element).get(`govtic:${name}`) || '';
const write = (modeling, element, name, value) =>
  modeling.updateProperties(element, { [`govtic:${name}`]: value || undefined });
const definitionOf = (element, type) => (getBusinessObject(element).eventDefinitions || []).find(d => is(d, type));
const processOf = bo => { while (bo && !is(bo, 'bpmn:Process')) bo = bo.$parent; return bo; };

// A govtic attribute as text or a select; `prefix` keeps the part before the value (user:, role:, =).
function Attribute({ element, id, name, label, description, options, prefix = '' }) {
  const modeling = useService('modeling');
  const debounce = useService('debounceInput');
  const props = { element, id, label, description,
    getValue: () => read(element, name).slice(prefix.length),
    setValue: value => write(modeling, element, name, prefix + (value || '')) };
  return options ? SelectEntry({ ...props, getOptions: () => options }) : TextFieldEntry({ ...props, debounce });
}

const PERFORMER_PREFIX = { user: 'user:', role: 'role:', capability: 'capability:', expression: '=' };
const performerKind = value => (!value ? '' : value.startsWith('=') ? 'expression'
  : ['starter', 'owner'].includes(value) ? value : value.split(':')[0]);

function PerformerKind({ element, id, label, options }) {
  const modeling = useService('modeling');
  return SelectEntry({ element, id, label, getOptions: () => options,
    getValue: () => performerKind(read(element, 'performer')),
    setValue: kind => write(modeling, element, 'performer', PERFORMER_PREFIX[kind] ?? kind) });
}

// govtic:Preset / govtic:Param entries edited as one "name=value" per line.
function Pairs({ element, id, label, description, type }) {
  const modeling = useService('modeling');
  const bpmnFactory = useService('bpmnFactory');
  const debounce = useService('debounceInput');
  const bo = getBusinessObject(element);
  return TextAreaEntry({ element, id, label, description, debounce, rows: 3,
    getValue: () => (bo.extensionElements?.values || []).filter(v => is(v, type))
      .map(v => `${v.name || ''}=${v.value || ''}`).join('\n'),
    setValue: text => {
      const pairs = (text || '').split('\n').filter(line => line.trim()).map(line => {
        const at = line.indexOf('=');
        return at < 0 ? { name: line.trim(), value: '' } : { name: line.slice(0, at).trim(), value: line.slice(at + 1).trim() };
      });
      const values = [...(bo.extensionElements?.values || []).filter(v => !is(v, type)),
        ...pairs.map(pair => bpmnFactory.create(type, pair))];
      const extensions = values.length ? bpmnFactory.create('bpmn:ExtensionElements', { values }) : undefined;
      if (extensions) { extensions.$parent = bo; values.forEach(v => { v.$parent = extensions; }); }
      modeling.updateProperties(element, { extensionElements: extensions });
    } });
}

// A sequence flow's condition, or a conditional event's.
function Condition({ element, id, label, description }) {
  const modeling = useService('modeling');
  const bpmnFactory = useService('bpmnFactory');
  const commandStack = useService('commandStack');
  const debounce = useService('debounceInput');
  const definition = definitionOf(element, 'bpmn:ConditionalEventDefinition');
  const target = definition || getBusinessObject(element);
  const key = definition ? 'condition' : 'conditionExpression';
  return TextFieldEntry({ element, id, label, description, debounce,
    getValue: () => target.get(key)?.body || '',
    setValue: value => {
      const expression = value ? bpmnFactory.create('bpmn:FormalExpression', { body: value }) : undefined;
      if (definition) commandStack.execute('element.updateModdleProperties', { element, moddleElement: definition, properties: { [key]: expression } });
      else modeling.updateProperties(element, { [key]: expression });
    } });
}

export default function ExecutionProperties(propertiesPanel, translate, choices) {
  propertiesPanel.registerProvider(500, this);
  this._translate = translate;
  this._choices = choices || {};
}
ExecutionProperties.$inject = ['propertiesPanel', 'translate', 'govticChoices'];

ExecutionProperties.prototype.getGroups = function (element) {
  return groups => {
    const bo = getBusinessObject(element);
    if (!processOf(bo)?.isExecutable) return groups;
    const t = this._translate;
    const choices = this._choices;
    const options = (list, empty) => [{ value: '', label: t(empty) }, ...(list || []).map(([value, label]) => ({ value, label }))];
    const entries = [];
    const add = (component, id, label, props = {}) => entries.push({ id: `govtic-${id}`, component, label: t(label),
      isEdited: component === Pairs ? isTextAreaEntryEdited : props.options || component === PerformerKind ? isSelectEntryEdited : isTextFieldEntryEdited,
      ...props, description: props.description && t(props.description) });

    if (isAny(element, ['bpmn:UserTask', 'bpmn:ManualTask', 'bpmn:Lane'])) {
      add(PerformerKind, 'performer', 'Performer', { options: [
        { value: '', label: t(is(element, 'bpmn:Lane') ? 'None' : 'Inherit from lane') },
        ...[['starter', 'Starter'], ['owner', 'Process owner'], ['user', 'User'], ['role', 'Role'],
          ['capability', 'Capability'], ['expression', 'Expression']].map(([value, label]) => ({ value, label: t(label) }))] });
      const kind = performerKind(read(element, 'performer'));
      const prefix = PERFORMER_PREFIX[kind];
      if (kind === 'user') add(Attribute, 'performer-user', 'User id', { name: 'performer', prefix });
      if (kind === 'role') add(Attribute, 'performer-role', 'Role', { name: 'performer', prefix, options: options(choices.roles, 'Choose') });
      if (kind === 'capability') add(Attribute, 'performer-capability', 'Capability', { name: 'performer', prefix, options: options(choices.capabilities, 'Choose') });
      if (kind === 'expression') add(Attribute, 'performer-expression', 'Expression', { name: 'performer', prefix, description: 'An expression giving the user id.' });
      add(Attribute, 'unit', 'Unit', { name: 'unit', options: options(choices.units, 'Process unit') });
    }
    if (is(element, 'bpmn:UserTask')) add(Attribute, 'template', 'Task template', { name: 'template', options: options(choices.templates, 'None') });
    if (isAny(element, ['bpmn:UserTask', 'bpmn:ManualTask'])) add(Attribute, 'due', 'Due in', { name: 'dueIn', description: 'ISO 8601 duration, for example P3D or PT4H.' });
    if (is(element, 'bpmn:UserTask')) add(Pairs, 'presets', 'Presets', { type: 'govtic:Preset', description: 'One name=value per line.' });
    if (is(element, 'bpmn:ServiceTask')) {
      add(Attribute, 'action', 'Action', { name: 'action', options: options(
        [['set', t('Set variables')], ['notify', t('Notify')], ['createTask', t('Create task')], ['updateRecord', t('Update record')], ['http', t('HTTP call')]], 'Choose') });
    }
    const sends = isAny(element, ['bpmn:SendTask', 'bpmn:IntermediateThrowEvent']);
    if (sends) add(Attribute, 'target', 'Target process', { name: 'targetProcess', options: options(choices.processes, 'None') });
    if (sends || (is(element, 'bpmn:ServiceTask') && read(element, 'action') === 'http')) {
      add(Attribute, 'connector', 'Connector', { name: 'connector', options: options(choices.connectors, sends ? 'None' : 'Choose') });
    }
    if (is(element, 'bpmn:ServiceTask') && read(element, 'action') === 'http') {
      add(Attribute, 'path', 'Path', { name: 'path' });
      add(Attribute, 'method', 'Method', { name: 'method' });
      add(Attribute, 'result', 'Result variable', { name: 'result' });
    }
    const calls = is(element, 'bpmn:CallActivity');
    if (sends || calls || is(element, 'bpmn:ServiceTask')) add(Pairs, 'params', 'Parameters', { type: 'govtic:Param', description: 'One name=expression per line.' });
    if (calls) add(Attribute, 'result', 'Result variable', { name: 'result' });
    if (isAny(element, ['bpmn:SendTask', 'bpmn:ReceiveTask']) || definitionOf(element, 'bpmn:MessageEventDefinition')) {
      add(Attribute, 'correlation', 'Correlation', { name: 'correlation', description: 'An expression matching the message to this process instance.' });
    }
    if (is(element, 'bpmn:StartEvent') && is(bo.$parent, 'bpmn:Process')) {
      add(Attribute, 'trigger', 'Start trigger', { name: 'trigger', options: options(
        [['task.created', t('Task created')], ['record.created', t('Record created')], ['record.updated', t('Record updated')]], 'None') });
      const trigger = read(element, 'trigger');
      if (trigger.startsWith('record.')) {
        add(Attribute, 'object-type', 'Record type', { name: 'objectType', options: options(
          [['work.task', t('Task')], ['work.project', t('Project')], ['governance.changeassessment', t('Change')], ['governance.contract', t('Contract')]], 'Choose') });
      }
      if (trigger === 'task.created') add(Attribute, 'filter', 'Task template', { name: 'filter', options: options(choices.templates, 'Any') });
    }
    const source = bo.sourceRef;
    // A default flow takes no condition; neither do the flows of parallel and event-based gateways.
    if ((is(element, 'bpmn:SequenceFlow') && source?.default !== bo
      && !isAny(source, ['bpmn:ParallelGateway', 'bpmn:EventBasedGateway']))
      || definitionOf(element, 'bpmn:ConditionalEventDefinition')) {
      add(Condition, 'condition', 'Condition expression', { description: 'For example: amount > 1000 and status == "open"' });
    }
    if (entries.length) groups.push({ id: 'govtic-execution', label: t('Execution'), component: Group, entries });
    return groups;
  };
};
