'use strict';

describe('Unit tests for Google Analytics page views', function () {
    var originalUrl, $rootScope, $location, ga;
    var verifyPath = '/auth/api/auth/registration/account-confirm-email/Mw:1tKx:fakekey';
    var resetPath = '/auth/api/password/reset/confirm/Nzg/cz8l-faketoken';

    // The app reads the page's address and referrer when it starts, so a
    // test sets them first.
    function startOn(path, referrer) {
        window.history.replaceState(null, '', path);
        Object.defineProperty(document, 'referrer', { value: referrer, configurable: true });
        angular.mock.module('evalai', function ($urlRouterProvider) {
            $urlRouterProvider.deferIntercept();
        });
        inject(function (_$rootScope_, _$location_, $window) {
            $rootScope = _$rootScope_;
            $location = _$location_;
            ga = $window.ga = jasmine.createSpy('ga');
        });
    }

    function pageView(path) {
        $location.path(path);
        $rootScope.$broadcast('$stateChangeSuccess');
    }

    beforeEach(function () {
        originalUrl = window.location.href;
    });

    afterEach(function () {
        window.history.replaceState(null, '', originalUrl);
        delete document.referrer;
        delete window.ga;
    });

    it('sends no key or token from a verification or reset link', function () {
        startOn(resetPath, window.location.origin + verifyPath);

        pageView(resetPath);
        pageView('/auth/login');

        expect(JSON.stringify(ga.calls.allArgs())).not.toMatch(/fakekey|Nzg|faketoken/);
        expect(ga.calls.allArgs().slice(0, 4)).toEqual([
            ['create', 'UA-45466017-2', 'auto'],
            ['set', 'location', window.location.origin + '/auth/api/password/reset/confirm/[Filtered]/[Filtered]'],
            ['set', 'referrer', window.location.origin + '/auth/api/auth/registration/account-confirm-email/[Filtered]'],
            ['send', 'pageview', '/auth/api/password/reset/confirm/[Filtered]/[Filtered]']
        ]);
        expect(ga.calls.mostRecent().args).toEqual(['send', 'pageview', '/auth/login']);
    });

    it('sends other addresses and referrers as they are', function () {
        startOn('/web/challenges/list?utm_source=newsletter', 'https://www.example.com/');

        pageView('/web/challenges/list');

        expect(ga.calls.allArgs()).toEqual([
            ['create', 'UA-45466017-2', 'auto'],
            ['set', 'location', window.location.origin + '/web/challenges/list?utm_source=newsletter'],
            ['send', 'pageview', '/web/challenges/list']
        ]);
    });
});
