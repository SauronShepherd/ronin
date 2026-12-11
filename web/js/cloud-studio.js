import { post } from './api.js';

let lastCloudAction = null;

const scopedCloudPath = path => `${path}?workspace_id=${encodeURIComponent(globalThis.roninStudioContext?.workspace || sessionStorage.getItem('ronin.workspace') || 'default')}`;

async function runCloudAction(action) {
  const output = document.querySelector('#cloud-result');
  lastCloudAction = action;
  try {
    const target = JSON.parse(document.querySelector('#cloud-target').value);
    if (!target || typeof target !== 'object' || Array.isArray(target)) {
      throw new Error('Cloud topology must be a JSON object.');
    }
    const path = scopedCloudPath(action === 'validate' ? '/v1/cloud-studio/validate' : '/v1/cloud-studio/plan');
    output.textContent = JSON.stringify(await post(path, target), null, 2);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    output.innerHTML = `<div class="error"><strong>Cloud operation failed.</strong><p>${message.replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}</p><button class="button" type="button" data-cloud-retry>Retry ${action === 'validate' ? 'validation' : 'plan'}</button></div>`;
  }
}

document.addEventListener('click', async event => {
  if (event.target.id !== 'cloud-validate') return;
  await runCloudAction('validate');
  return;
});

document.addEventListener('click', event => {
  if (!event.target.closest('[data-cloud-retry]') || !lastCloudAction) return;
  runCloudAction(lastCloudAction);
});

document.addEventListener('submit', async event => {
  if (event.target.id !== 'cloud-plan-form') return;
  event.preventDefault();
  await runCloudAction('plan');
});
