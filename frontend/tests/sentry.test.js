'use strict';

describe('Unit tests for Sentry reporting', function () {
    beforeEach(angular.mock.module('evalai', function ($urlRouterProvider) {
        // Otherwise the first digest starts the app's own first state change.
        $urlRouterProvider.deferIntercept();
    }));

    var sentryReporting, urlSecrets, $rootScope, Sentry, client, pageLoadSpan, scope, $provide, config, page;

    beforeEach(inject(function (_sentryReporting_, _urlSecrets_, _$rootScope_) {
        sentryReporting = _sentryReporting_;
        urlSecrets = _urlSecrets_;
        $rootScope = _$rootScope_;

        client = { name: 'client' };
        pageLoadSpan = jasmine.createSpyObj('pageLoadSpan', ['updateName', 'setAttributes']);
        Sentry = jasmine.createSpyObj('Sentry', [
            'init',
            'browserTracingIntegration',
            'replayIntegration',
            'startBrowserTracingPageLoadSpan',
            'startBrowserTracingNavigationSpan',
            'captureException',
            'getCurrentScope'
        ]);
        scope = jasmine.createSpyObj('scope', ['setTransactionName']);
        Sentry.getCurrentScope.and.returnValue(scope);
        Sentry.init.and.returnValue(client);
        Sentry.browserTracingIntegration.and.returnValue('tracing');
        Sentry.replayIntegration.and.returnValue('replay');
        Sentry.startBrowserTracingPageLoadSpan.and.returnValue(pageLoadSpan);
        $provide = jasmine.createSpyObj('$provide', ['decorator']);
        config = {
            API: 'https://eval.ai/api/',
            ENVIRONMENT: 'production',
            RELEASE: '486ad919',
            SENTRY_DSN: 'https://key@o1.ingest.us.sentry.io/2',
            SENTRY_TRACES_SAMPLE_RATE: 0.1
        };
        page = {
            href: 'https://eval.ai/web/challenges/challenge-page/2561/leaderboard',
            pathname: '/web/challenges/challenge-page/2561/leaderboard'
        };
    }));

    describe('setUp', function () {
        it('leaves Sentry off without a DSN, as in local development', function () {
            delete config.SENTRY_DSN;

            expect(sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets)).toBeNull();
            expect(Sentry.init).not.toHaveBeenCalled();
            expect($provide.decorator).not.toHaveBeenCalled();
        });

        it('leaves Sentry off when its script did not load', function () {
            expect(sentryReporting.setUp(undefined, config, $provide, page, urlSecrets)).toBeNull();
            expect($provide.decorator).not.toHaveBeenCalled();
        });

        it('starts Sentry with the environment, release and sample rates of the config', function () {
            var started = sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);

            var options = Sentry.init.calls.mostRecent().args[0];
            expect(options.dsn).toBe(config.SENTRY_DSN);
            expect(options.environment).toBe('production');
            expect(options.release).toBe('486ad919');
            expect(options.tracesSampleRate).toBe(0.1);
            expect(options.integrations).toEqual(['tracing', 'replay']);
            expect(Sentry.browserTracingIntegration).toHaveBeenCalledWith({
                instrumentPageLoad: false,
                instrumentNavigation: false
            });
            expect(options.replaysSessionSampleRate).toBe(0);
            expect(options.replaysOnErrorSampleRate).toBe(1.0);
            expect(started.pageLoadSpan).toBe(pageLoadSpan);
            expect($provide.decorator).toHaveBeenCalledWith('$exceptionHandler', jasmine.any(Array));
        });

        describe('with a secret in a URL', function () {
            var verifyPage = 'https://eval.ai/auth/api/auth/registration/account-confirm-email/Mw:1tKx:fakekey';
            var resetPage = 'https://eval.ai/auth/api/password/reset/confirm/Nzg/cz8l-faketoken';
            var secrets = ['fakekey', 'Nzg', 'faketoken'];

            function expectNoSecrets(sent) {
                var text = JSON.stringify(sent);
                secrets.forEach(function (secret) {
                    expect(text).not.toContain(secret);
                });
            }

            it('filters it out of an error, wherever the URL is', function () {
                sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);
                var beforeSend = Sentry.init.calls.mostRecent().args[0].beforeSend;

                var sent = beforeSend({
                    request: { url: verifyPage, headers: { Referer: resetPage } },
                    breadcrumbs: [
                        { category: 'navigation', data: { from: resetPage, to: '/auth/login' } },
                        {
                            category: 'xhr',
                            data: {
                                url: 'https://eval.ai/api/auth/registration/account-confirm-email/Mw:1tKx:fakekey/',
                                status_code: 404
                            }
                        }
                    ]
                }, {});

                expectNoSecrets(sent);
                expect(sent.request.url).toBe(
                    'https://eval.ai/auth/api/auth/registration/account-confirm-email/[Filtered]');
                expect(sent.request.headers.Referer).toBe(
                    'https://eval.ai/auth/api/password/reset/confirm/[Filtered]/[Filtered]');
                expect(sent.breadcrumbs[1].data).toEqual({
                    url: 'https://eval.ai/api/auth/registration/account-confirm-email/[Filtered]/',
                    status_code: 404
                });
            });

            it('filters it out of a span name and attributes', function () {
                sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);
                var beforeSendSpan = Sentry.init.calls.mostRecent().args[0].beforeSendSpan;

                var sent = beforeSendSpan({
                    name: 'GET ' + resetPage,
                    attributes: { 'url.full': verifyPage, 'http.response.status_code': 200 }
                });

                expectNoSecrets(sent);
                expect(sent.attributes['http.response.status_code']).toBe(200);
            });

            it('filters it out of allauth\'s own verification and reset links', function () {
                sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);
                var beforeSend = Sentry.init.calls.mostRecent().args[0].beforeSend;

                var sent = beforeSend({
                    breadcrumbs: [
                        { data: { url: 'https://eval.ai/api/allauth/accounts/confirm-email/Mw:1tKx:fakekey/' } },
                        { data: { url: 'https://eval.ai/api/allauth/accounts/password/reset/key/2s-cz8l-faketoken/' } }
                    ]
                }, {});

                expectNoSecrets(sent);
                expect(sent.breadcrumbs[0].data.url).toBe(
                    'https://eval.ai/api/allauth/accounts/confirm-email/[Filtered]/');
                expect(sent.breadcrumbs[1].data.url).toBe(
                    'https://eval.ai/api/allauth/accounts/password/reset/key/[Filtered]/');
            });

            it('filters it out, and records no replay, when the route name has encoded letters', function () {
                var encodedVerifyPage = 'https://eval.ai/auth/api/auth/registration/' +
                    '%61ccount-confirm-email/Mw:1tKx:fakekey';
                var encodedResetPage = 'https://eval.ai/auth/api/password/reset/%63onfirm/Nzg/cz8l-faketoken';
                [encodedVerifyPage, encodedResetPage].forEach(function (href) {
                    Sentry.init.calls.reset();
                    Sentry.replayIntegration.calls.reset();

                    sentryReporting.setUp(Sentry, config, $provide, {
                        href: href,
                        pathname: href.replace('https://eval.ai', '')
                    }, urlSecrets);
                    var options = Sentry.init.calls.mostRecent().args[0];

                    expect(Sentry.replayIntegration).not.toHaveBeenCalled();
                    expect(options.integrations).toEqual(['tracing']);
                    expectNoSecrets(Sentry.startBrowserTracingPageLoadSpan.calls.mostRecent().args[1]);
                    expectNoSecrets(options.beforeSend({ request: { url: href } }, {}));
                });
            });

            it('filters it out of a URL encoded inside another, as Google Analytics sends the page', function () {
                sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);
                var beforeSendSpan = Sentry.init.calls.mostRecent().args[0].beforeSendSpan;

                var sent = beforeSendSpan({
                    name: 'POST www.google-analytics.com',
                    attributes: {
                        'url.full': 'https://www.google-analytics.com/g/collect?v=2' +
                            '&dl=https%3A%2F%2Feval.ai%2Fauth%2Fapi%2Fauth%2Fregistration' +
                            '%2Faccount-confirm-email%2FMw%3A1tKx%3Afakekey' +
                            '&dp=%2Fauth%2Fapi%2Fpassword%2Freset%2Fconfirm%2FNzg%2Fcz8l-faketoken&dt=EvalAI'
                    }
                });

                expectNoSecrets(sent);
                expect(sent.attributes['url.full']).toBe('https://www.google-analytics.com/g/collect?v=2' +
                    '&dl=https%3A%2F%2Feval.ai%2Fauth%2Fapi%2Fauth%2Fregistration' +
                    '%2Faccount-confirm-email%2F[Filtered]' +
                    '&dp=%2Fauth%2Fapi%2Fpassword%2Freset%2Fconfirm%2F[Filtered]%2F[Filtered]&dt=EvalAI');
            });

            it('sends other URLs as they are', function () {
                sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);
                var beforeSend = Sentry.init.calls.mostRecent().args[0].beforeSend;
                var urls = [
                    page.href,
                    // The reset form posts its token in the body, not the URL.
                    'https://eval.ai/api/auth/password/reset/confirm/'
                ];

                urls.forEach(function (url) {
                    expect(beforeSend({ request: { url: url } }, {}).request.url).toBe(url);
                });
            });

            it('records no replay of a page load that starts on a link with one', function () {
                [verifyPage, resetPage].forEach(function (href) {
                    Sentry.init.calls.reset();
                    Sentry.replayIntegration.calls.reset();

                    var started = sentryReporting.setUp(Sentry, config, $provide, {
                        href: href,
                        pathname: href.replace('https://eval.ai', '')
                    }, urlSecrets);

                    expect(Sentry.replayIntegration).not.toHaveBeenCalled();
                    expect(Sentry.init.calls.mostRecent().args[0].integrations).toEqual(['tracing']);
                    expect(started.pageLoadSpan).toBe(pageLoadSpan);
                });
                var names = Sentry.startBrowserTracingPageLoadSpan.calls.allArgs().map(function (args) {
                    return args[1].name;
                });
                expect(names).toEqual([
                    '/auth/api/auth/registration/account-confirm-email/[Filtered]',
                    '/auth/api/password/reset/confirm/[Filtered]/[Filtered]'
                ]);
            });
        });

        it('drops errors from GitHub\'s star button script, not from EvalAI\'s own', function () {
            sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);
            var denyUrls = Sentry.init.calls.mostRecent().args[0].denyUrls;

            function denied(url) {
                return denyUrls.some(function (pattern) { return pattern.test(url); });
            }
            expect(denied('https://buttons.github.io/buttons.js')).toBe(true);
            expect(denied('https://eval.ai/dist/js/controllers.min.js')).toBe(false);
            expect(denied('https://eval.ai/dist/vendors/vendor.js')).toBe(false);
            expect(denied('https://github.com/Cloud-CV/EvalAI')).toBe(false);
        });

        it('drops a script that fails to parse, which a desktop app ran in the page', function () {
            sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);

            expect(Sentry.init.calls.mostRecent().args[0].ignoreErrors).toEqual([
                'SyntaxError: Illegal return statement'
            ]);
        });

        it('sends trace headers to the API only, not to other hosts such as S3', function () {
            sentryReporting.setUp(Sentry, config, $provide, page, urlSecrets);

            expect(Sentry.init.calls.mostRecent().args[0].tracePropagationTargets).toEqual([
                'https://eval.ai/api/'
            ]);
        });
    });

    describe('reportingExceptionHandler', function () {
        var $delegate, handler;

        beforeEach(function () {
            $delegate = jasmine.createSpy('$delegate');
            handler = sentryReporting.reportingExceptionHandler(Sentry, $delegate);
        });

        it('reports an error AngularJS caught and still logs it', function () {
            var error = new Error('broken');

            handler(error, '<div ng-click="go()">');

            expect($delegate).toHaveBeenCalledWith(error, '<div ng-click="go()">');
            expect(Sentry.captureException).toHaveBeenCalledWith(error, {
                extra: { cause: '<div ng-click="go()">' }
            });
        });

        it('does not report a rejected API call, which the backend reports', function () {
            handler('Possibly unhandled rejection: {"data":{"detail":"Not found."},"status":404,' +
                '"config":{"method":"GET","url":"https://eval.ai/api/challenges/1"},"statusText":"Not Found"}');

            expect($delegate).toHaveBeenCalled();
            expect(Sentry.captureException).not.toHaveBeenCalled();
        });

        it('does not report a rejection without a reason, such as a cancelled dialog', function () {
            handler('Possibly unhandled rejection: undefined');

            expect($delegate).toHaveBeenCalled();
            expect(Sentry.captureException).not.toHaveBeenCalled();
        });

        it('does not report a state change replaced by a newer one, or cancelled on purpose', function () {
            ['transition superseded', 'transition prevented', 'transition aborted'].forEach(function (message) {
                var error = new Error(message);

                handler(error, 'Possibly unhandled rejection: {}');

                expect($delegate).toHaveBeenCalledWith(error, 'Possibly unhandled rejection: {}');
            });
            expect(Sentry.captureException).not.toHaveBeenCalled();
        });

        it('reports a state change that failed', function () {
            var error = new Error('transition failed');

            handler(error, 'Possibly unhandled rejection: {}');

            expect(Sentry.captureException).toHaveBeenCalledWith(error, {
                extra: { cause: 'Possibly unhandled rejection: {}' }
            });
        });

        it('reports a thrown error with a routine state change\'s message', function () {
            var error = new Error('transition superseded');

            handler(error, '<a ui-sref="web.dashboard">');

            expect(Sentry.captureException).toHaveBeenCalled();
        });

        it('does not report a template that got no response, as when the page is left', function () {
            [
                // The minified AngularJS, as on eval.ai.
                '[$templateRequest:tpload] http://errors.angularjs.org/1.7.0/$templateRequest/tpload?' +
                    'p0=dist%2Fviews%2Fweb%2Fpartials%2Ffooter.html&p1=-1&p2=',
                // The full one.
                '[$templateRequest:tpload] Failed to load template: dist/views/web/partials/footer.html ' +
                    '(HTTP status: -1 )\nhttp://errors.angularjs.org/1.7.0/$templateRequest/tpload?' +
                    'p0=dist%2Fviews%2Fweb%2Fpartials%2Ffooter.html&p1=-1&p2='
            ].forEach(function (message) {
                handler(new Error(message));
            });

            expect($delegate).toHaveBeenCalledTimes(2);
            expect(Sentry.captureException).not.toHaveBeenCalled();
        });

        it('reports a template the server refused, or that is missing', function () {
            [
                '[$templateRequest:tpload] http://errors.angularjs.org/1.7.0/$templateRequest/tpload?' +
                    'p0=dist%2Fviews%2Fweb%2Fold.html&p1=404&p2=Not%20Found',
                '[$templateRequest:tpload] Failed to load template: dist/views/web/old.html ' +
                    '(HTTP status: 502 Bad Gateway)'
            ].forEach(function (message) {
                handler(new Error(message));
            });

            expect(Sentry.captureException).toHaveBeenCalledTimes(2);
        });

        it('reports any other unhandled rejection', function () {
            var rejections = [
                'Possibly unhandled rejection: frontend failure',
                'Possibly unhandled rejection: {"status":"failed"}',
                'Possibly unhandled rejection: null'
            ];
            rejections.forEach(function (rejection) {
                handler(rejection);

                expect(Sentry.captureException).toHaveBeenCalledWith(rejection, {
                    extra: { cause: undefined }
                });
            });
        });
    });

    describe('nameSpansByState', function () {
        var started;

        beforeEach(function () {
            started = { Sentry: Sentry, client: client, pageLoadSpan: pageLoadSpan };
            sentryReporting.nameSpansByState(started, $rootScope);
        });

        // As ui-router announces a state change: its start, then, once
        // AngularJS has run what the start queued, how it ended.
        function transition(name, outcome) {
            var state = { name: name };
            $rootScope.$broadcast('$stateChangeStart', state);
            $rootScope.$digest();
            $rootScope.$broadcast(outcome || '$stateChangeSuccess', state);
        }

        it('names the page load after the first state', function () {
            transition('web.challenge-main.challenge-page.overview');

            expect(pageLoadSpan.updateName).toHaveBeenCalledWith('web.challenge-main.challenge-page.overview');
            expect(pageLoadSpan.setAttributes).toHaveBeenCalledWith({ 'sentry.segment.name.source': 'route' });
            expect(scope.setTransactionName).toHaveBeenCalledWith('web.challenge-main.challenge-page.overview');
            expect(Sentry.startBrowserTracingNavigationSpan).not.toHaveBeenCalled();
        });

        it('names the page load as soon as the first state change starts, before it can time out', function () {
            $rootScope.$broadcast('$stateChangeStart', { name: 'web.dashboard' });
            $rootScope.$digest();

            expect(pageLoadSpan.updateName).toHaveBeenCalledWith('web.dashboard');
        });

        it('starts a navigation span named after each later state', function () {
            transition('home');
            transition('web.dashboard');

            expect(pageLoadSpan.updateName.calls.count()).toBe(1);
            expect(Sentry.startBrowserTracingNavigationSpan).toHaveBeenCalledWith(client, {
                op: 'navigation',
                name: 'web.dashboard',
                attributes: { 'sentry.segment.name.source': 'route' }
            });
        });

        it('starts the span before the state change sends its requests, so they join its trace',
            inject(function ($http, $httpBackend) {
                $httpBackend.whenGET(/\.html/).respond('');
                transition('home');
                var requestsSentBeforeSpan;
                Sentry.startBrowserTracingNavigationSpan.and.callFake(function () {
                    requestsSentBeforeSpan = $http.pendingRequests.length;
                });
                // Sooner than ui-router, which asks for the state's template
                // and data only after every listener has seen the start.
                $rootScope.$on('$stateChangeStart', function () {
                    $http.get('dist/views/web/dashboard.html');
                });

                $rootScope.$broadcast('$stateChangeStart', { name: 'web.dashboard' });
                $rootScope.$digest();

                expect(requestsSentBeforeSpan).toBe(0);
                expect($http.pendingRequests.length).toBe(1);
            }));

        it('names the page load after where a redirect lands, not the state it left', function () {
            // As route-config does: cancel the parent state and go to its child
            // while the parent's start is still being announced.
            $rootScope.$on('$stateChangeStart', function (event, toState) {
                if (toState.name === 'web.challenge-main') {
                    event.preventDefault();
                    $rootScope.$broadcast('$stateChangeStart', { name: 'web.challenge-main.challenge-list' });
                }
            });
            $rootScope.$broadcast('$stateChangeStart', { name: 'web.challenge-main' });
            $rootScope.$broadcast('$stateChangeCancel', { name: 'web.challenge-main' });
            $rootScope.$digest();

            expect(pageLoadSpan.updateName.calls.allArgs()).toEqual([['web.challenge-main.challenge-list']]);
            expect(scope.setTransactionName.calls.allArgs()).toEqual([['web.challenge-main.challenge-list']]);
        });

        it('leaves out a state change that a listener of its start cancels', function () {
            transition('home');
            // Registered after nameSpansByState's listener, so it cancels
            // the state change only once that listener has seen it.
            $rootScope.$on('$stateChangeStart', function (event) {
                event.preventDefault();
            });
            transition('web.dashboard', '$stateChangeCancel');

            expect(Sentry.startBrowserTracingNavigationSpan).not.toHaveBeenCalled();
            expect(scope.setTransactionName.calls.allArgs()).toEqual([['home']]);
        });

        it('keeps a state change that fails, whose trace holds the request that failed', function () {
            transition('home');
            transition('web.profile', '$stateChangeError');

            expect(Sentry.startBrowserTracingNavigationSpan).toHaveBeenCalledWith(client, jasmine.objectContaining({
                name: 'web.profile'
            }));
        });

        it('does nothing while Sentry is off', function () {
            var rootScope = jasmine.createSpyObj('$rootScope', ['$on']);

            sentryReporting.nameSpansByState(null, rootScope);

            expect(rootScope.$on).not.toHaveBeenCalled();
        });
    });
});
