const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../static/js/utils.js'), 'utf8');

function harness(choices, selectedIndex = 0) {
  class Element {
    constructor(tagName = 'DIV') {
      this.tagName = tagName.toUpperCase(); this.children = []; this.dataset = {}; this.style = {};
      this.attributes = new Map(); this.listeners = new Map(); this.className = ''; this.disabled = false;
      this.textContent = ''; this.parentNode = null;
    }
    get parentElement() { return this.parentNode; }
    get classList() {
      const node = this;
      const tokens = () => new Set(node.className.split(/\s+/).filter(Boolean));
      return {
        contains(value) { return tokens().has(value); },
        add(...values) { const all = tokens(); values.forEach(v => all.add(v)); node.className = [...all].join(' '); },
        remove(...values) { node.className = [...tokens()].filter(v => !values.includes(v)).join(' '); },
        toggle(value, force) { const on = force ?? !this.contains(value); this[on ? 'add' : 'remove'](value); return on; },
        [Symbol.iterator]() { return tokens()[Symbol.iterator](); }
      };
    }
    set innerHTML(value) { assert.equal(value, '', 'Only clearing the dropdown may use innerHTML'); this.children = []; }
    appendChild(child) {
      if (child.parentNode) child.parentNode.children.splice(child.parentNode.children.indexOf(child), 1);
      this.children.push(child); child.parentNode = this; return child;
    }
    insertBefore(child, before) { this.children.splice(this.children.indexOf(before), 0, child); child.parentNode = this; }
    setAttribute(name, value) { this.attributes.set(name, String(value)); }
    getAttribute(name) { return this.attributes.get(name) ?? null; }
    addEventListener(name, listener) { if (!this.listeners.has(name)) this.listeners.set(name, []); this.listeners.get(name).push(listener); }
    dispatchEvent(event) { for (const listener of this.listeners.get(event.type) || []) listener(event); return !event.defaultPrevented; }
    getBoundingClientRect() { return {left: 20, top: 40, bottom: 80, width: 240}; }
    matches(selector) {
      if (!selector.startsWith('.')) return this.tagName === selector.toUpperCase();
      return selector.slice(1).split('.').every(value => this.classList.contains(value));
    }
    querySelectorAll(selector) { return this.children.flatMap(child => [child, ...child.querySelectorAll(selector)]).filter(child => child.matches(selector)); }
    querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  }
  class Select extends Element {
    constructor() { super('select'); this.options = []; this.index = selectedIndex; }
    get selectedIndex() { return this.index; }
    set selectedIndex(value) { this.index = value >= 0 && value < this.options.length ? value : -1; }
    get value() { return this.options[this.index]?.value ?? ''; }
    set value(value) { this.index = this.options.findIndex(option => option.value === value); }
  }
  class Event {
    constructor(type, options = {}) { this.type = type; Object.assign(this, options); this.defaultPrevented = false; this.stopped = false; }
    preventDefault() { this.defaultPrevented = true; }
    stopPropagation() { this.stopped = true; }
  }
  const root = new Element(), select = new Select(), observers = [];
  root.appendChild(select);
  for (const [index, choice] of choices.entries()) {
    const option = new Element('option');
    Object.assign(option, {value: choice.value ?? String(index), text: choice.text ?? 'Choice ' + index,
      disabled: Boolean(choice.disabled)});
    if (choice.groupDisabled !== undefined) {
      const group = new Element('optgroup'); group.disabled = choice.groupDisabled;
      select.appendChild(group); group.appendChild(option);
    } else select.appendChild(option);
    select.options.push(option);
  }
  const document = {readyState: 'loading', body: root, addEventListener() {},
    createElement: name => new Element(name), querySelectorAll: selector => root.querySelectorAll(selector)};
  const window = {innerWidth: 1000, innerHeight: 800, addEventListener() {}};
  const context = {document, window, HTMLSelectElement: Select, Event, console,
    MutationObserver: class { constructor(callback) { this.callback = callback; observers.push(this); } observe() {} }};
  vm.runInNewContext(source, context);
  window.setupCustomSelect(select);
  const wrapper = select.parentNode, trigger = wrapper.querySelector('.custom-select-trigger');
  const dropdown = wrapper.querySelector('.custom-select-dropdown'), events = [];
  for (const type of ['input', 'change']) select.addEventListener(type, event => events.push([event.type, select.value]));
  return {select, wrapper, trigger, dropdown, events, window,
    key(key) { const event = new Event('keydown', {key}); trigger.dispatchEvent(event); return event; },
    open() { trigger.dispatchEvent(new Event('click')); },
    choose(index) { dropdown.children[index].dispatchEvent(new Event('click')); },
    mutate() { observers.at(-1).callback([{type: 'attributes'}]); }};
}

test('closed arrow opens without changing the value or firing input/change', () => {
  const h = harness([{}, {}]);
  assert.equal(h.key('ArrowDown').defaultPrevented, true);
  assert.equal(h.select.selectedIndex, 0);
  assert.equal(h.trigger.getAttribute('aria-expanded'), 'true');
  assert.deepEqual(h.events, []);
});

test('ArrowDown skips consecutive disabled options and emits exactly one change', () => {
  const h = harness([{}, {disabled: true}, {disabled: true}, {}]); h.open();
  h.key('ArrowDown');
  assert.equal(h.select.selectedIndex, 3);
  assert.deepEqual(h.events, [['input', '3'], ['change', '3']]);
});

test('ArrowUp skips consecutive disabled options in reverse', () => {
  const h = harness([{}, {disabled: true}, {disabled: true}, {}], 3); h.open();
  h.key('ArrowUp');
  assert.equal(h.select.selectedIndex, 0);
  assert.deepEqual(h.events, [['input', '0'], ['change', '0']]);
});

test('disabled optgroups block mouse and keyboard selection without disabling the option itself', () => {
  const h = harness([{}, {groupDisabled: true}, {}]); h.open();
  assert.equal(h.select.options[1].disabled, false);
  h.choose(1); assert.equal(h.select.selectedIndex, 0); assert.deepEqual(h.events, []);
  h.key('ArrowDown'); assert.equal(h.select.selectedIndex, 2);
  assert.equal(h.dropdown.children[1].classList.contains('is-disabled'), true);
});

test('boundaries, empty lists and all-disabled choices never invent a change', () => {
  for (const [choices, index] of [[[], -1], [[{disabled: true}, {disabled: true}], -1], [[{}], 0]]) {
    const h = harness(choices, index); h.open(); h.key('ArrowUp'); h.key('ArrowDown');
    assert.equal(h.select.selectedIndex, index); assert.deepEqual(h.events, []);
  }
});

test('an unselected list moves to the first or last available option', () => {
  const h = harness([{disabled: true}, {}, {}, {disabled: true}], -1); h.open();
  h.key('ArrowUp'); assert.equal(h.select.selectedIndex, 2);
  h.select.selectedIndex = -1; h.events.length = 0;
  h.key('ArrowDown'); assert.equal(h.select.selectedIndex, 1);
  assert.deepEqual(h.events, [['input', '1'], ['change', '1']]);
});

test('a disabled select never opens or changes through keyboard or mouse', () => {
  const h = harness([{}, {}]); h.select.disabled = true; h.mutate();
  h.open(); h.key('ArrowDown'); h.key('Enter'); h.choose(1);
  assert.equal(h.trigger.disabled, true);
  assert.equal(h.trigger.getAttribute('aria-expanded'), 'false');
  assert.equal(h.select.selectedIndex, 0); assert.deepEqual(h.events, []);
});

test('mouse selection keeps disabled guards and the original event contract', () => {
  const h = harness([{}, {disabled: true}, {}]); h.open();
  h.choose(1); assert.equal(h.select.selectedIndex, 0); assert.deepEqual(h.events, []);
  h.choose(2); assert.equal(h.select.selectedIndex, 2);
  assert.deepEqual(h.events, [['input', '2'], ['change', '2']]);
  assert.equal(h.trigger.getAttribute('aria-expanded'), 'false');
});

test('Escape closes only an expanded dropdown, leaving the parent dialog to a second Escape', () => {
  const h = harness([{}, {}]); h.open();
  const first = h.key('Escape');
  assert.equal(h.trigger.getAttribute('aria-expanded'), 'false');
  assert.equal(first.defaultPrevented, true); assert.equal(first.stopped, true);
  const second = h.key('Escape');
  assert.equal(second.defaultPrevented, false); assert.equal(second.stopped, false);
  assert.deepEqual(h.events, []);
});

test('Tab closes the dropdown without cancelling ordinary focus navigation', () => {
  const h = harness([{}, {}]); h.open();
  const event = h.key('Tab');
  assert.equal(h.trigger.getAttribute('aria-expanded'), 'false');
  assert.equal(event.defaultPrevented, false); assert.deepEqual(h.events, []);
});

test('programmatic value and selectedIndex still synchronize without manufacturing change events', () => {
  const h = harness([{}, {disabled: true}, {}]);
  h.select.value = '2'; assert.equal(h.select.selectedIndex, 2);
  h.select.selectedIndex = 1;
  assert.equal(h.select.value, '1');
  assert.equal(h.trigger.querySelector('.custom-select-label').textContent, 'Choice 1');
  assert.deepEqual(h.events, []);
});

test('live disabled changes are checked at the moment the key is pressed', () => {
  const h = harness([{}, {}, {}]); h.open();
  h.select.options[1].disabled = true;
  h.key('ArrowDown'); assert.equal(h.select.selectedIndex, 2);
  h.select.options[1].disabled = false; h.mutate();
  h.key('ArrowUp'); assert.equal(h.select.selectedIndex, 1);
});

test('option accessibility states follow native selection and inherited disabling', () => {
  const h = harness([{}, {groupDisabled: true}, {}]);
  assert.equal(h.dropdown.children[0].getAttribute('role'), 'option');
  assert.equal(h.dropdown.children[0].getAttribute('aria-selected'), 'true');
  assert.equal(h.dropdown.children[1].getAttribute('aria-disabled'), 'true');
  h.select.value = '2';
  assert.equal(h.dropdown.children[0].getAttribute('aria-selected'), 'false');
  assert.equal(h.dropdown.children[2].getAttribute('aria-selected'), 'true');
});

test('reinitialization does not duplicate wrappers, handlers or unsafe option rendering', () => {
  const text = '<img src=x onerror=bad()>', h = harness([{text}, {}]);
  h.window.setupCustomSelect(h.select);
  assert.equal(h.select.parentNode, h.wrapper);
  assert.equal(h.trigger.listeners.get('keydown').length, 1);
  assert.equal(h.dropdown.children[0].querySelector('.custom-select-option-text').textContent, text);
});
