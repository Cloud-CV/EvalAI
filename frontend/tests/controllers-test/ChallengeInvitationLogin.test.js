'use strict';

describe('Challenge invitations for existing accounts', function () {
    beforeEach(angular.mock.module('evalai'));

    var createController, utilities, $rootScope, $state, session;

    beforeEach(inject(function ($controller, _utilities_, _$rootScope_, _$state_) {
        utilities = _utilities_;
        $rootScope = _$rootScope_;
        $state = _$state_;
        session = {};
        spyOn($state, 'go');
        spyOn($rootScope, 'notify');
        spyOn(utilities, 'getData').and.callFake(function (key) {
            return key === 'userKey' ? session : null;
        });
        spyOn(utilities, 'sendRequest').and.callFake(function (request) {
            if (request.method === 'GET') {
                request.callback.onSuccess({status: 200, data: {requires_login: true}});
            } else {
                request.callback.onSuccess({status: 200});
            }
        });
        createController = function () {
            return $controller('ChallengeInviteCtrl', {$scope: $rootScope.$new()});
        };
    }));

    it('requires sign-in before sending an acceptance request', function () {
        session = null;
        var vm = createController();
        expect(vm.requiresLogin).toBe(true);
        expect(vm.signedIn).toBe(false);
        vm.registerChallengeParticipant();
        expect(utilities.sendRequest.calls.count()).toBe(1);
    });

    it('sends only acceptance from the current session without account edits', function () {
        var vm = createController();
        expect(vm.signedIn).toBe(true);
        vm.registerChallengeParticipant();
        var request = utilities.sendRequest.calls.mostRecent().args[0];
        expect(request.method).toBe('PATCH');
        expect(request.token).toBe(session);
        expect(request.data).toEqual({});
        expect($state.go).toHaveBeenCalledWith('web.dashboard');
    });
});
