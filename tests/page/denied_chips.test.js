const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { deniedChips } = require(path.join(__dirname, '../../src/sayso/templates/page_state.js'));

test('denied command names its round and the rule to allow', () => {
  assert.deepEqual(deniedChips([{ rule: 'Bash(curl *)', command: 'curl -s https://stage', round: 24 }]),
    [{ rule: 'Bash(curl *)', title: 'curl -s https://stage', text: 'Ответчику отказано: curl -s https://stage (раунд 24)', button: 'разрешить Bash(curl *)' }]);
});

test('long denied command is cut to 60 characters with the full one in the title', () => {
  const command = `curl ${'x'.repeat(70)}`;
  const [chip] = deniedChips([{ rule: 'Bash(curl *)', command, round: 1 }]);
  assert.deepEqual([chip.text, chip.title], [`Ответчику отказано: ${command.slice(0, 59)}… (раунд 1)`, command]);
});

test('responder without denials shows no chips', () => {
  assert.deepEqual(deniedChips(undefined), []);
});
