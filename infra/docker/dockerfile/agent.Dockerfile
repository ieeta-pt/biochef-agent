# The agent, as a container. The build context is the repository's root:
#
#   docker compose -f infra/docker/compose.yaml build
#
# One image for every process of a node: the API (the default command), the page
# (`python -m ui`), the keys (`python -m node.keys`) and the database
# (`python -m store migrate`).
#
# Debian rather than alpine: snakemake shells out for every rule and the tools
# it runs are ordinary glibc binaries pulled from the registry, so a musl base
# would be a trap that only springs once a real tool is used. So would an older
# Debian: the tools are built on Ubuntu 24.04, and a third of them ask for a
# newer glibc or libstdc++ than Debian 12 has.
FROM python:3.13-slim-trixie

# samtools is linked with libcurl, which the image does not have.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libcurl4t64 \
 && rm -rf /var/lib/apt/lists/*

# Pinned requirements only, and in their own layer, so an edit to the source
# does not reinstall ninety packages. The build should fail if a pin no longer
# resolves rather than quietly installing something adjacent.
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

# Not root. The agent executes tool binaries pulled from a registry, and running
# them as uid 0 would leave the container boundary as the only thing between an
# untrusted binary and everything the container can reach.
#
# The code in /app stays root's, so a step cannot rewrite the agent that runs it.
# Everything the agent keeps goes under /data: mount a volume there, and it takes
# this owner the first time.
RUN useradd --create-home --uid 10001 agent \
 && install -d -o agent -g agent -m 0750 /data
USER agent

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BIOCHEF_TOOL_CACHE=/data/tool-cache

EXPOSE 8000

# uvicorn directly rather than run.sh, which exists to build a virtualenv on a
# developer's machine. The image already has the dependencies.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
