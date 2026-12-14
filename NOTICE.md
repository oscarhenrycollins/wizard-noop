# Source and license notice

This app starts from Wizard App Manager's reference template (MIT, copyright Humanity Labs) and follows the
health-data connector pattern of `wizard-oura`. Distributed under the MIT License (see LICENSE); no warranty.

It implements the receiver side of NOOP's documented self-hosted push protocol 1.0 (`docs/PUSH_PROTOCOL.md` in
https://github.com/ryanbr/noop). No NOOP code is copied or bundled; NOOP does not ship, operate or endorse receivers.
The view loads the centrally maintained `/wizard-os-home/core/app-client.js`. Python and the base image keep their
upstream licenses. No public app repository or signed publication is created by the builder helpers.
