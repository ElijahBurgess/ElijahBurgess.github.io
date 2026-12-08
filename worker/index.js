const GOOGLE_VERIFICATION_PATH = '/google43c3fa07e4f754c4.html';
const GOOGLE_VERIFICATION_BODY = 'google-site-verification: google43c3fa07e4f754c4.html';
const CANONICAL_HOST = 'www.eliburgessconsulting.com';
const APEX_HOST = 'eliburgessconsulting.com';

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
          return Response.redirect(target.toString(), 301);
        }
        if (needsWww) {
          return Response.redirect(target.toString(), 301);
        }
        return probeResp;
      }

      return Response.redirect(target.toString(), 301);
    }

    return env.ASSETS.fetch(request);
  },
};
