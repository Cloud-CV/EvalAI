'use strict';

describe('Unit tests for utilities.sendRequest', function () {
    beforeEach(angular.mock.module('evalai', function ($urlRouterProvider) {
        $urlRouterProvider.deferIntercept();
    }));

    var utilities, $httpBackend, url;

    beforeEach(inject(function (_utilities_, _$httpBackend_, EnvironmentConfig) {
        utilities = _utilities_;
        $httpBackend = _$httpBackend_;
        url = EnvironmentConfig.API + 'challenges/challenge/2561/';
    }));

    afterEach(function () {
        $httpBackend.verifyNoOutstandingExpectation();
        $httpBackend.verifyNoOutstandingRequest();
    });

    // The error handler's response.
    function errorFor() {
        var onError = jasmine.createSpy('onError');
        utilities.sendRequest({
            url: 'challenges/challenge/2561/',
            method: 'GET',
            token: null,
            callback: { onSuccess: jasmine.createSpy('onSuccess'), onError: onError }
        });
        $httpBackend.flush();
        expect(onError).toHaveBeenCalledTimes(1);
        return onError.calls.mostRecent().args[0];
    }

    it('gives a request that got no response an error in the API\'s shape', function () {
        // As the browser reports a request sent offline or cut off.
        $httpBackend.expectGET(url).respond(-1, null);

        var response = errorFor();

        expect(response.status).toBe(-1);
        expect(response.data).toEqual({
            error: 'Could not reach EvalAI. Please check your connection and try again.'
        });
    });

    it('passes on the errors the API sends as they are', function () {
        $httpBackend.expectGET(url).respond(404, { error: 'Challenge does not exist' });

        var response = errorFor();

        expect(response.status).toBe(404);
        expect(response.data).toEqual({ error: 'Challenge does not exist' });
    });

    it('passes on an error response with no body as it is', function () {
        $httpBackend.expectGET(url).respond(502, '');

        expect(errorFor().data).toBe('');
    });
});

describe('Unit tests for utilities.getTimezoneAbbr', function () {
    beforeEach(angular.mock.module('evalai', function ($urlRouterProvider) {
        $urlRouterProvider.deferIntercept();
    }));

    var utilities, originalDateTimeFormat;

    beforeEach(inject(function (_utilities_) {
        utilities = _utilities_;
        originalDateTimeFormat = Intl.DateTimeFormat;
    }));

    afterEach(function () {
        Intl.DateTimeFormat = originalDateTimeFormat;
    });

    function mockIntlTimezone(tzName, formattedAbbr) {
        Intl.DateTimeFormat = function () {
            return {
                resolvedOptions: function () {
                    return { timeZone: tzName };
                },
                formatToParts: function () {
                    return [
                        { type: 'month', value: '7' },
                        { type: 'timeZoneName', value: formattedAbbr }
                    ];
                }
            };
        };
    }

    it('resolves Europe/Kyiv to EEST in summer when moment-timezone lacks the alias', function () {
        var originalZone = moment.tz.zone;
        spyOn(moment.tz, 'zone').and.callFake(function (name) {
            if (name === 'Europe/Kyiv') {
                return null;
            }
            return originalZone.call(moment.tz, name);
        });
        mockIntlTimezone('Europe/Kyiv', 'GMT+3');

        expect(utilities.getTimezoneAbbr('2026-07-01T12:00:00Z')).toEqual('EEST');
    });

    it('resolves Europe/Kyiv to EET in winter when moment-timezone lacks the alias', function () {
        var originalZone = moment.tz.zone;
        spyOn(moment.tz, 'zone').and.callFake(function (name) {
            if (name === 'Europe/Kyiv') {
                return null;
            }
            return originalZone.call(moment.tz, name);
        });
        mockIntlTimezone('Europe/Kyiv', 'GMT+2');

        expect(utilities.getTimezoneAbbr('2026-01-15T12:00:00Z')).toEqual('EET');
    });

    it('uses the provided timestamp rather than getTimezoneOffset for DST zones', function () {
        mockIntlTimezone('America/Los_Angeles', 'PDT');

        expect(utilities.getTimezoneAbbr('2026-07-01T12:00:00Z')).toEqual('PDT');
        expect(utilities.getTimezoneAbbr('2026-01-15T12:00:00Z')).toEqual('PST');
    });

    it('falls back to current time for null or undefined date inputs', function () {
        var originalZone = moment.tz.zone;
        spyOn(moment.tz, 'zone').and.callFake(function (name) {
            if (name === 'Europe/Kyiv') {
                return null;
            }
            return originalZone.call(moment.tz, name);
        });
        mockIntlTimezone('Europe/Kyiv', 'GMT+3');

        expect(['EET', 'EEST']).toContain(utilities.getTimezoneAbbr(null));
        expect(['EET', 'EEST']).toContain(utilities.getTimezoneAbbr(undefined));
    });

    it('uses Intl formatToParts when an IANA zone is missing from moment-timezone and aliases', function () {
        spyOn(moment.tz, 'zone').and.returnValue(null);
        spyOn(moment.tz, 'guess');
        mockIntlTimezone('Mars/Olympus_Mons', 'MTC+2');

        expect(utilities.getTimezoneAbbr('2026-07-01T12:00:00Z')).toEqual('MTC+2');
        expect(moment.tz.guess).not.toHaveBeenCalled();
    });
});
