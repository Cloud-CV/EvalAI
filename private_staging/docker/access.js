'use strict';

const statusLine = document.getElementById('status');
const titles = { login: 'Sign in', logout: 'Signed in' };

async function session() {
  const response = await fetch('/access/session', { cache: 'no-store', redirect: 'error' });
  if (!response.ok) throw new Error('Session unavailable');
  return response.json();
}

function unavailable() {
  statusLine.textContent = 'The service is unavailable.';
}

async function display() {
  const user = await session();
  const operation = user.signedIn ? 'logout' : 'login';
  document.querySelector('h1').textContent = titles[operation];
  for (const form of document.forms) form.hidden = form.id !== operation;
  statusLine.textContent = 'Private access only.';
}

async function submit(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('button');
  button.disabled = true;
  try {
    const body = new URLSearchParams(new FormData(form));
    form.reset();
    const user = await session();
    const response = await fetch('/access/' + form.id, {
      method: 'POST',
      headers: { 'X-CSRFToken': user.csrf },
      body,
      redirect: 'error',
    });
    if (response.status === 204) {
      await display();
    } else {
      statusLine.textContent = response.status === 429
        ? 'Please wait before trying again.'
        : 'Unable to complete this request.';
    }
  } catch {
    unavailable();
  } finally {
    button.disabled = false;
  }
}

for (const form of document.forms) form.addEventListener('submit', submit);
display().catch(unavailable);
