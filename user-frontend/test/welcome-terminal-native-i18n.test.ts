import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import cn from "../src/i18n/resources/cn.ts";
import en from "../src/i18n/resources/en.ts";

const source = readFileSync(new URL("../src/components/welcome/terminal-native-page.tsx", import.meta.url), "utf8");
const finalCtaSource = readFileSync(new URL("../src/components/welcome/final-cta.tsx", import.meta.url), "utf8");
const cjkPattern = /[㐀-鿿]/;

test("终端风格欢迎页使用保留的 terminalNative i18n key", () => {
  assert.match(source, /useTranslation/);
  assert.match(source, /t\("terminalNative\.hero\.tagline"\)/);
  assert.match(source, /t\("terminalNative\.features\.title"\)/);
  assert.match(source, /t\("terminalNative\.heroTerminal\.title"\)/);
  assert.doesNotMatch(source, cjkPattern);
});

test("终端风格欢迎页不再展示商业定价信息", () => {
  assert.doesNotMatch(source, /terminalNative\.pricing/);
  assert.doesNotMatch(source, /id="pricing"/);
  assert.doesNotMatch(finalCtaSource, /#pricing/);
  assert.equal("pricing" in cn.terminalNative, false);
  assert.equal("pricing" in en.terminalNative, false);
});

test("终端风格欢迎页私有化按钮指向独立页面", () => {
  assert.match(source, /<HeaderAction to="\/self-hosting">/);
  assert.doesNotMatch(source, /selfHostingActionLink|SELF_HOSTING_DOC_LINK/);
});
