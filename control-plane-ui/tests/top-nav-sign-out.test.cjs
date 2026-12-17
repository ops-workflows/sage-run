const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const typescript = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

const sourceRoot = path.resolve(__dirname, '../src');
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, parent, ...options) {
  return originalResolve.call(
    this,
    request.startsWith('@/') ? path.join(sourceRoot, request.slice(2)) : request,
    parent,
    ...options,
  );
};
for (const extension of ['.ts', '.tsx']) {
  Module._extensions[extension] = (module, filename) => {
    const result = typescript.transpileModule(fs.readFileSync(filename, 'utf8'), {
      compilerOptions: {
        module: typescript.ModuleKind.CommonJS,
        jsx: typescript.JsxEmit.ReactJSX,
        target: typescript.ScriptTarget.ES2022,
      },
      fileName: filename,
    });
    module._compile(result.outputText, filename);
  };
}

function renderTopNav(userInfo) {
  const states = [false, userInfo, true];
  const originalState = React.useState;
  const originalEffect = React.useEffect;
  const originalRef = React.useRef;
  const navPath = require.resolve('../src/components/top-nav.tsx');
  const nextNavPath = require.resolve('next/navigation');
  const themePath = require.resolve('../src/components/theme-provider.tsx');
  require.cache[nextNavPath] = {
    id: nextNavPath,
    filename: nextNavPath,
    loaded: true,
    exports: { usePathname: () => '/' },
  };
  require.cache[themePath] = {
    id: themePath,
    filename: themePath,
    loaded: true,
    exports: { useTheme: () => ({ theme: 'light', toggle: () => {} }) },
  };
  try {
    React.useState = () => [states.shift(), () => {}];
    React.useEffect = () => {};
    React.useRef = () => ({ current: null });
    delete require.cache[navPath];
    const { TopNav } = require(navPath);
    return renderToStaticMarkup(React.createElement(TopNav));
  } finally {
    React.useState = originalState;
    React.useEffect = originalEffect;
    React.useRef = originalRef;
    delete require.cache[navPath];
    delete require.cache[themePath];
    delete require.cache[require.resolve('next/navigation')];
  }
}

test('account popover renders Sign out link when signOutUrl is configured', () => {
  const html = renderTopNav({
    userId: 'alice@example.com',
    groups: ['platform-admin'],
    signOutUrl:
      '/oauth2/sign_out?rd=https%3A%2F%2Fidp.example.com%2Ftenant%2Foauth2%2Fv2.0%2Flogout',
  });
  assert.match(
    html,
    /href="\/oauth2\/sign_out\?rd=https%3A%2F%2Fidp\.example\.com%2Ftenant%2Foauth2%2Fv2\.0%2Flogout"/,
  );
  assert.match(html, /Sign out/);
});

test('account popover omits Sign out link when signOutUrl is absent or unsafe', () => {
  const withoutUrl = renderTopNav({
    userId: 'alice@example.com',
    groups: ['task-viewer'],
  });
  assert.doesNotMatch(withoutUrl, /Sign out/);

  const unsafeUrl = renderTopNav({
    userId: 'alice@example.com',
    groups: ['task-viewer'],
    signOutUrl: 'javascript:alert(1)',
  });
  assert.doesNotMatch(unsafeUrl, /Sign out/);
});

test('safeSignOutUrl accepts safe relative and http(s) targets and rejects unsafe inputs', () => {
  const { safeSignOutUrl } = require('../src/lib/api.ts');

  assert.equal(safeSignOutUrl('/oauth2/sign_out'), '/oauth2/sign_out');
  assert.equal(safeSignOutUrl('  /logout  '), '/logout');
  assert.equal(
    safeSignOutUrl('https://auth.example.com/logout'),
    'https://auth.example.com/logout',
  );
  assert.equal(
    safeSignOutUrl('http://localhost:4180/oauth2/sign_out'),
    'http://localhost:4180/oauth2/sign_out',
  );

  for (const invalid of [
    null,
    undefined,
    '',
    '   ',
    '//evil.example.com/logout',
    '/\\evil.example.com',
    '/\n/evil.example.com',
    '/\t/evil.example.com',
    '/\r/evil.example.com',
    'https://auth.example.com/\nlogout',
    'https://:80',
    'javascript:alert(1)',
    'data:text/html,hi',
  ]) {
    assert.equal(safeSignOutUrl(invalid), null, `expected null for ${JSON.stringify(invalid)}`);
  }
});
