/**
 * Проксі до Gemini (і до nz.ua) на Cloudflare Workers.
 *
 * Навіщо. Google відмовляє нашому серверу за геолокацією вихідного IP:
 * generateContent повертає 400 FAILED_PRECONDITION «User location is not
 * supported», хоча той самий ключ працює з домашнього комп'ютера. Запит,
 * пропущений через воркер, виходить з адрес Cloudflare, які не заблоковані.
 *
 * Те саме з nz.ua: Cloudflare перед сайтом відповідає IP дата-центру
 * 403 cf-mitigated. Шлях /nz/... воркер пересилає на https://nz.ua/...
 * (у боті NZ_PROXY_URL=<адреса воркера>/nz).
 *
 * Ключ тут НЕ зберігається: він їде у заголовку x-goog-api-key від бота і
 * просто пересилається далі. Тому компрометація воркера не є компрометацією
 * ключа — але відкритий релей усе одно чужий, і секрет нижче захищає не ключ,
 * а нашу безкоштовну квоту запитів.
 *
 * Встановлення: Cloudflare -> Workers & Pages -> Create -> Worker, вставити
 * цей файл, задати змінну PROXY_SECRET (Settings -> Variables), Deploy.
 */

const UPSTREAM = "https://generativelanguage.googleapis.com";
const NZ = "https://nz.ua";
const NZ_PREFIX = "/nz";

export default {
  async fetch(request, env) {
    // 404, а не 403: відповідь «сюди потрібен пароль» підтверджує, що за
    // адресою щось є, і перетворює випадкового сканера на зацікавленого
    if (env.PROXY_SECRET && request.headers.get("x-proxy-secret") !== env.PROXY_SECRET) {
      return new Response("Not Found", { status: 404 });
    }

    const url = new URL(request.url);
    const headers = new Headers(request.headers);
    // секрет далі не їде, Host підставить сам fetch
    headers.delete("x-proxy-secret");
    headers.delete("host");

    const hasBody = request.method !== "GET" && request.method !== "HEAD";
    const init = {
      method: request.method,
      headers,
      body: hasBody ? request.body : undefined,
    };

    const path = url.pathname;
    if (path !== NZ_PREFIX && !path.startsWith(NZ_PREFIX + "/")) {
      return fetch(UPSTREAM + path + url.search, init);
    }
    return proxyNz(url, init);
  },
};

async function proxyNz(url, init) {
  const target = NZ + (url.pathname.slice(NZ_PREFIX.length) || "/") + url.search;
  // редиректи віддаємо боту: curl піде за ними сам, але вже через воркер
  const upstream = await fetch(target, { ...init, redirect: "manual" });
  const resp = new Response(upstream.body, upstream);
  const self = url.origin + NZ_PREFIX;

  const location = resp.headers.get("location");
  if (location) {
    if (location.startsWith(NZ)) {
      resp.headers.set("location", self + location.slice(NZ.length));
    } else if (location.startsWith("/") && !location.startsWith("//")) {
      resp.headers.set("location", self + location);
    }
  }

  // Domain=nz.ua не підходить до хоста воркера — curl такі cookie відкине,
  // і сесія (PHPSESSID) загубиться. Без Domain cookie прив'язується до воркера.
  const cookies = upstream.headers.getSetCookie();
  if (cookies.length) {
    resp.headers.delete("set-cookie");
    for (const cookie of cookies) {
      resp.headers.append("set-cookie", cookie.replace(/;\s*domain=[^;]*/gi, ""));
    }
  }
  return resp;
}
