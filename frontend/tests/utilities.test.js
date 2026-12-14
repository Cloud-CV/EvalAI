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
