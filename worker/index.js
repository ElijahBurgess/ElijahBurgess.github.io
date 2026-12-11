const GOOGLE_VERIFICATION_PATH = '/google43c3fa07e4f754c4.html';
const GOOGLE_VERIFICATION_BODY = 'google-site-verification: google43c3fa07e4f754c4.html';
const CANONICAL_HOST = 'www.eliburgessconsulting.com';
const APEX_HOST = 'eliburgessconsulting.com';

const STATIC_ASSET_RE =
  /\.(?:ico|svg|png|jpe?g|webp|avif|gif|css|mjs|js|map|woff2?|ttf|eot|webmanifest|pdf)$/i;
const TRACKED_PARAMS = [
  'utm_source',
  'utm_medium',
  'utm_campaign',
  'utm_content',
  'utm_term',
  'ref',
];

function truncate(value, maxLen) {
  if (!value) return '';
  const str = String(value);
  return str.length > maxLen ? str.slice(0, maxLen) : str;
}

function isBookingManagePath(pathname) {
  return pathname.toLowerCase().startsWith('/booking/manage');
}

function shouldLogPath(pathname) {
  if (pathname === GOOGLE_VERIFICATION_PATH) return false;
  if (pathname.startsWith('/_astro/') || pathname.startsWith('/images/')) return false;
  if (STATIC_ASSET_RE.test(pathname)) return false;
  return true;
}

function parseReferer(rawReferer) {
  if (!rawReferer) return { refererHost: '', referer: '' };
  try {
    const refUrl = new URL(rawReferer);
    return {
      refererHost: truncate(refUrl.hostname, 128),
      referer: truncate(`${refUrl.origin}${refUrl.pathname}`, 300),
    };
  } catch {
    return { refererHost: '', referer: '' };
  }
}

function logVisit(request, url, status, event, redirectTo = '') {
  try {
    if (!shouldLogPath(url.pathname)) return;

    const sensitive = isBookingManagePath(url.pathname);
    const cf = request.cf || {};
    const entry = {
      event,
      host: url.hostname,
      path: sensitive ? '/booking/manage/' : url.pathname,
      status,
      method: request.method,
      ip: request.headers.get('cf-connecting-ip') || '',
      country: cf.country || '',
      region: cf.region || '',
      regionCode: cf.regionCode || '',
      city: cf.city || '',
      postalCode: cf.postalCode || '',
      colo: cf.colo || '',
      asn: typeof cf.asn === 'number' ? cf.asn : null,
      asOrg: cf.asOrganization || '',
      refererHost: '',
      referer: '',
      ua: truncate(request.headers.get('user-agent'), 256),
      acceptLang: truncate(request.headers.get('accept-language'), 64),
      secFetchMode: request.headers.get('sec-fetch-mode') || '',
      secFetchDest: request.headers.get('sec-fetch-dest') || '',
    };

    if (!sensitive) {
      const { refererHost, referer } = parseReferer(request.headers.get('referer'));
      entry.refererHost = refererHost;
      entry.referer = referer;
      for (const key of TRACKED_PARAMS) {
        const val = truncate(url.searchParams.get(key), 120);
        if (val) entry[key] = val;
      }
    }

    if (redirectTo) {
      entry.redirectTo = sensitive ? `https://${CANONICAL_HOST}/booking/manage/` : redirectTo;
    }

    console.log(JSON.stringify(entry));
  } catch {
    // Never let telemetry logging break a response.
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // 1. Keep Google Search Console verification 200 OK on both apex and www
    if (url.pathname === GOOGLE_VERIFICATION_PATH) {
      return new Response(request.method === 'HEAD' ? null : GOOGLE_VERIFICATION_BODY, {
        status: 200,
        headers: {
          'Content-Type': 'text/html; charset=utf-8',
          'Cache-Control': 'public, max-age=300',
          'X-Content-Type-Options': 'nosniff',
          'Referrer-Policy': 'strict-origin-when-cross-origin',
          'X-Frame-Options': 'SAMEORIGIN',
          'Strict-Transport-Security': 'max-age=31536000; includeSubDomains; preload',
        },
      });
    }

    const isGetOrHead = request.method === 'GET' || request.method === 'HEAD';
    const needsWww = url.hostname === APEX_HOST;
    const lastSegment = url.pathname.split('/').pop() || '';
    const needsSlash =
      url.pathname !== '/' &&
      !url.pathname.endsWith('/') &&
      !lastSegment.includes('.');

    if (isGetOrHead && (needsWww || needsSlash)) {
      const target = new URL(url.toString());
      if (needsWww) {
        target.hostname = CANONICAL_HOST;
      }

      if (needsSlash) {
        const probeUrl = new URL(target.toString());
        probeUrl.pathname = `${url.pathname}/`;
        const probeResp = await env.ASSETS.fetch(new Request(probeUrl.toString(), request));
        if (probeResp.status !== 404) {
          target.pathname = `${url.pathname}/`;
          logVisit(request, url, 301, 'redirect', `${target.origin}${target.pathname}`);
          return Response.redirect(target.toString(), 301);
        }
        if (needsWww) {
          return Response.redirect(target.toString(), 301);
        }
        return probeResp;
      }

      logVisit(request, url, 301, 'redirect', `${target.origin}${target.pathname}`);
      return Response.redirect(target.toString(), 301);
    }

    const response = await env.ASSETS.fetch(request);
    if (isGetOrHead && response.status >= 200 && response.status < 400) {
      logVisit(request, url, response.status, 'page_hit');
    }
    return response;
  },
};
