# Build the proxy image rootlessly, then test it offline with a fixture.
podman-smoke:
    bash tools/podman-smoke.sh
