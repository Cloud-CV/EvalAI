'use strict';

describe('Unit tests for Sentry reporting', function () {
    beforeEach(angular.mock.module('evalai'));

    var sentryReporting, $rootScope, Sentry, client, pageLoadSpan, scope, $provide, config;

    beforeEach(inject(function (_sentryReporting_, _$rootScope_) {
        sentryReporting = _sentryReporting_;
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
    }));

    describe('setUp', function () {
        it('leaves Sentry off without a DSN, as in local development', function () {
            delete config.SENTRY_DSN;

            expect(sentryReporting.setUp(Sentry, config, $provide)).toBeNull();
            expect(Sentry.init).not.toHaveBeenCalled();
            expect($provide.decorator).not.toHaveBeenCalled();
        });

        it('leaves Sentry off when its script did not load', function () {
            expect(sentryReporting.setUp(undefined, config, $provide)).toBeNull();
            expect($provide.decorator).not.toHaveBeenCalled();
        });

        it('starts Sentry with the environment, release and sample rates of the config', function () {
            var started = sentryReporting.setUp(Sentry, config, $provide);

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

        it('sends trace headers to the API only, not to other hosts such as S3', function () {
            sentryReporting.setUp(Sentry, config, $provide);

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
            handler('Possibly unhandled rejection: {"status":400}');

            expect($delegate).toHaveBeenCalled();
            expect(Sentry.captureException).not.toHaveBeenCalled();
        });
    });

    describe('nameSpansByState', function () {
        var started;

        beforeEach(function () {
            started = { Sentry: Sentry, client: client, pageLoadSpan: pageLoadSpan };
            sentryReporting.nameSpansByState(started, $rootScope);
        });

        it('names the page load after the first state', function () {
            $rootScope.$broadcast('$stateChangeStart', { name: 'web.challenge-main.challenge-page.overview' });

            expect(pageLoadSpan.updateName).toHaveBeenCalledWith('web.challenge-main.challenge-page.overview');
            expect(pageLoadSpan.setAttributes).toHaveBeenCalledWith({ 'sentry.segment.name.source': 'route' });
            expect(scope.setTransactionName).toHaveBeenCalledWith('web.challenge-main.challenge-page.overview');
            expect(Sentry.startBrowserTracingNavigationSpan).not.toHaveBeenCalled();
        });

        it('starts a navigation span named after each later state', function () {
            $rootScope.$broadcast('$stateChangeStart', { name: 'home' });
            $rootScope.$broadcast('$stateChangeStart', { name: 'web.dashboard' });

            expect(pageLoadSpan.updateName.calls.count()).toBe(1);
            expect(Sentry.startBrowserTracingNavigationSpan).toHaveBeenCalledWith(client, {
                op: 'navigation',
                name: 'web.dashboard',
                attributes: { 'sentry.segment.name.source': 'route' }
            });
        });

        it('does nothing while Sentry is off', function () {
            var rootScope = jasmine.createSpyObj('$rootScope', ['$on']);

            sentryReporting.nameSpansByState(null, rootScope);

            expect(rootScope.$on).not.toHaveBeenCalled();
        });
    });
});
