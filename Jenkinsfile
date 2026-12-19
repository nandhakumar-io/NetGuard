pipeline {
    agent any

    triggers {
        // Auto-build & deploy on push (webhook) or via 2-minute SCM poll fallback
        githubPush()
        pollSCM('H/2 * * * *')
    }

    options {
        disableConcurrentBuilds()
        timestamps()
        timeout(time: 30, unit: 'MINUTES')
        buildDiscarder(logRotator(numToKeepStr: '20'))
    }

    environment {
        DEPLOY_HOST       = "172.17.1.6"
        DEPLOY_USER       = "kenpachi-prod"
        DEPLOY_DIR        = "/opt/NetGuard"
        SSH_CRED_ID       = "kenpachi-prod"
        GHCR_CRED_ID      = "ghcr-creds"

        BACKEND_IMAGE     = "ghcr.io/nandhakumar-io/netguard-backend"
        FRONTEND_IMAGE    = "ghcr.io/nandhakumar-io/netguard-frontend"
        IMAGE_TAG         = "${BUILD_NUMBER}"
        VITE_API_BASE_URL = "/api/v1"
        DOCKER_BUILDKIT   = "1"
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
                script {
                    env.GIT_SHORT = sh(script: 'git rev-parse --short HEAD', returnStdout: true).trim()
                    echo "Building NetGuard commit ${env.GIT_SHORT} as tag ${env.IMAGE_TAG}"
                }
            }
        }

        stage('Build Images') {
            parallel {
                stage('Backend Image') {
                    steps {
                        sh '''
                            docker build \
                                -t "${BACKEND_IMAGE}:${IMAGE_TAG}" \
                                -f backend/Dockerfile \
                                ./backend
                        '''
                    }
                }
                stage('Frontend Builder & Image') {
                    steps {
                        sh '''
                            docker build \
                                --target builder \
                                --build-arg VITE_API_BASE_URL="${VITE_API_BASE_URL}" \
                                -t "${FRONTEND_IMAGE}:builder-${IMAGE_TAG}" \
                                -f frontend/Dockerfile \
                                ./frontend

                            docker build \
                                --build-arg VITE_API_BASE_URL="${VITE_API_BASE_URL}" \
                                -t "${FRONTEND_IMAGE}:${IMAGE_TAG}" \
                                -f frontend/Dockerfile \
                                ./frontend
                        '''
                    }
                }
            }
        }

        stage('Lint & Tests') {
            parallel {
                stage('Backend Lint (ruff)') {
                    steps {
                        sh '''
                            docker run --rm --entrypoint "" \
                                -v "$PWD/backend:/app" -w /app \
                                "${BACKEND_IMAGE}:${IMAGE_TAG}" \
                                ruff check --no-cache --select E9,F63,F7,F82 app
                        '''
                        script {
                            def styleRc = sh(
                                script: '''
                                    docker run --rm --entrypoint "" \
                                        -v "$PWD/backend:/app" -w /app \
                                        "${BACKEND_IMAGE}:${IMAGE_TAG}" \
                                        ruff check --no-cache app
                                ''',
                                returnStatus: true
                            )
                            if (styleRc != 0) {
                                echo "ruff reported non-fatal lint findings -- marking build UNSTABLE"
                                currentBuild.result = 'UNSTABLE'
                            }
                        }
                    }
                }
                stage('Backend Tests (pytest)') {
                    steps {
                        sh '''
                            docker run --rm --entrypoint "" \
                                -v "$PWD/backend:/app" -w /app \
                                "${BACKEND_IMAGE}:${IMAGE_TAG}" \
                                pytest -p no:cacheprovider -q
                        '''
                    }
                }
                stage('Alembic Single-Head Check') {
                    steps {
                        sh '''
                            HEAD_COUNT=$(docker run --rm --entrypoint "" \
                                -v "$PWD/backend:/app" -w /app \
                                "${BACKEND_IMAGE}:${IMAGE_TAG}" \
                                alembic heads | wc -l)
                            if [ "$HEAD_COUNT" -ne 1 ]; then
                                echo "Expected 1 Alembic head, found ${HEAD_COUNT}"
                                exit 1
                            fi
                        '''
                    }
                }
                stage('Frontend Lint (eslint)') {
                    steps {
                        sh '''
                            docker run --rm \
                                "${FRONTEND_IMAGE}:builder-${IMAGE_TAG}" \
                                npm run lint
                        '''
                    }
                }
            }
        }

        stage('Security & Supply Chain') {
            parallel {
                stage('Secret Scan (gitleaks)') {
                    steps {
                        script {
                            def exitCode = sh(
                                script: 'docker run --rm -v "$PWD:/repo" zricethezav/gitleaks:latest detect --source=/repo --report-path=/repo/gitleaks-report.json',
                                returnStatus: true
                            )
                            if (exitCode != 0) {
                                echo "gitleaks detected potential secrets -- see gitleaks-report.json"
                                currentBuild.result = 'UNSTABLE'
                            }
                        }
                        archiveArtifacts artifacts: 'gitleaks-report.json', allowEmptyArchive: true
                    }
                }
                stage('Backend Image Scan (Trivy)') {
                    steps {
                        sh '''
                            docker run --rm \
                                -v /var/run/docker.sock:/var/run/docker.sock \
                                -v "$PWD:/report" \
                                aquasec/trivy:latest image \
                                --format json --output /report/trivy-backend-report.json \
                                --severity HIGH,CRITICAL \
                                "${BACKEND_IMAGE}:${IMAGE_TAG}"

                            docker run --rm \
                                -v /var/run/docker.sock:/var/run/docker.sock \
                                aquasec/trivy:latest image \
                                --exit-code 1 --severity CRITICAL --ignore-unfixed \
                                "${BACKEND_IMAGE}:${IMAGE_TAG}"
                        '''
                        archiveArtifacts artifacts: 'trivy-backend-report.json', allowEmptyArchive: true
                    }
                }
                stage('Frontend Image Scan (Trivy)') {
                    steps {
                        sh '''
                            docker run --rm \
                                -v /var/run/docker.sock:/var/run/docker.sock \
                                -v "$PWD:/report" \
                                aquasec/trivy:latest image \
                                --format json --output /report/trivy-frontend-report.json \
                                --severity HIGH,CRITICAL \
                                "${FRONTEND_IMAGE}:${IMAGE_TAG}"

                            docker run --rm \
                                -v /var/run/docker.sock:/var/run/docker.sock \
                                aquasec/trivy:latest image \
                                --exit-code 1 --severity CRITICAL --ignore-unfixed \
                                "${FRONTEND_IMAGE}:${IMAGE_TAG}"
                        '''
                        archiveArtifacts artifacts: 'trivy-frontend-report.json', allowEmptyArchive: true
                    }
                }
                stage('SBOM Generation (Syft)') {
                    steps {
                        sh '''
                            docker run --rm \
                                -v /var/run/docker.sock:/var/run/docker.sock \
                                anchore/syft:latest \
                                "${BACKEND_IMAGE}:${IMAGE_TAG}" \
                                -o cyclonedx-json > sbom-backend.json

                            docker run --rm \
                                -v /var/run/docker.sock:/var/run/docker.sock \
                                anchore/syft:latest \
                                "${FRONTEND_IMAGE}:${IMAGE_TAG}" \
                                -o cyclonedx-json > sbom-frontend.json
                        '''
                        archiveArtifacts artifacts: 'sbom-*.json', allowEmptyArchive: true
                    }
                }
            }
        }

        stage('Push Images to GHCR') {
            steps {
                withCredentials([usernamePassword(
                    credentialsId: env.GHCR_CRED_ID,
                    usernameVariable: 'GHCR_USER',
                    passwordVariable: 'GHCR_TOKEN'
                )]) {
                    sh '''
                        printf '%s\n' "$GHCR_TOKEN" | docker login ghcr.io -u "$GHCR_USER" --password-stdin
                        docker push "${BACKEND_IMAGE}:${IMAGE_TAG}"
                        docker push "${FRONTEND_IMAGE}:${IMAGE_TAG}"
                    '''
                }
            }
        }

        stage('Auto-Deploy to Remote Host') {
            steps {
                sshagent([env.SSH_CRED_ID]) {
                    script {
                        def prevTags = sh(
                            script: '''
                                ssh -o StrictHostKeyChecking=no -o BatchMode=yes "${DEPLOY_USER}@${DEPLOY_HOST}" bash -s -- "${DEPLOY_DIR}" <<'EOF'
set -euo pipefail
DEPLOY_DIR="$1"
if [ -f "${DEPLOY_DIR}/.env" ]; then
    B_TAG=$(grep -E '^BACKEND_TAG=' "${DEPLOY_DIR}/.env" | tail -n1 | cut -d= -f2 || true)
    F_TAG=$(grep -E '^FRONTEND_TAG=' "${DEPLOY_DIR}/.env" | tail -n1 | cut -d= -f2 || true)
    echo "${B_TAG}:${F_TAG}"
fi
EOF
                            ''',
                            returnStdout: true
                        ).trim()

                        def parts = prevTags.split(':', -1)
                        def prevBackendTag = parts.length > 0 ? parts[0] : ''
                        def prevFrontendTag = parts.length > 1 ? parts[1] : ''

                        try {
                            sh '''
                                SSH_OPTS="-o StrictHostKeyChecking=no -o BatchMode=yes"
                                REMOTE="${DEPLOY_USER}@${DEPLOY_HOST}"

                                ssh $SSH_OPTS "$REMOTE" "mkdir -p ${DEPLOY_DIR}/docker ${DEPLOY_DIR}/opa ${DEPLOY_DIR}/garafana ${DEPLOY_DIR}/scripts && rm -rf ${DEPLOY_DIR}/docker-compose.yaml"
                                scp $SSH_OPTS docker-compose.yaml .env.example .env.device-gateway.example "${REMOTE}:${DEPLOY_DIR}/"
                                scp -r $SSH_OPTS docker/* "${REMOTE}:${DEPLOY_DIR}/docker/"
                                scp -r $SSH_OPTS opa/* "${REMOTE}:${DEPLOY_DIR}/opa/"
                                scp -r $SSH_OPTS garafana/* "${REMOTE}:${DEPLOY_DIR}/garafana/"
                                scp -r $SSH_OPTS scripts/* "${REMOTE}:${DEPLOY_DIR}/scripts/"
                            '''

                            withCredentials([usernamePassword(
                                credentialsId: env.GHCR_CRED_ID,
                                usernameVariable: 'GHCR_USER',
                                passwordVariable: 'GHCR_TOKEN'
                            )]) {
                                sh '''
                                    printf '%s\n' "$GHCR_TOKEN" | ssh -o StrictHostKeyChecking=no -o BatchMode=yes "${DEPLOY_USER}@${DEPLOY_HOST}" "docker login ghcr.io -u '${GHCR_USER}' --password-stdin"
                                '''
                            }

                            sh '''
                                ssh -o StrictHostKeyChecking=no -o BatchMode=yes "${DEPLOY_USER}@${DEPLOY_HOST}" bash -s -- "${BACKEND_IMAGE}" "${FRONTEND_IMAGE}" "${IMAGE_TAG}" "${DEPLOY_DIR}" <<'EOF'
set -euo pipefail
BACKEND_IMAGE="$1"
FRONTEND_IMAGE="$2"
IMAGE_TAG="$3"
DEPLOY_DIR="$4"

cd "${DEPLOY_DIR}"
test -f .env || { echo "Missing ${DEPLOY_DIR}/.env on target host"; exit 1; }
test -f .env.device-gateway || { echo "Missing ${DEPLOY_DIR}/.env.device-gateway on target host"; exit 1; }

docker pull "${BACKEND_IMAGE}:${IMAGE_TAG}"
docker pull "${FRONTEND_IMAGE}:${IMAGE_TAG}"

grep -q '^BACKEND_TAG=' .env && sed -i -E "s/^BACKEND_TAG=.*/BACKEND_TAG=${IMAGE_TAG}/" .env || echo "BACKEND_TAG=${IMAGE_TAG}" >> .env
grep -q '^FRONTEND_TAG=' .env && sed -i -E "s/^FRONTEND_TAG=.*/FRONTEND_TAG=${IMAGE_TAG}/" .env || echo "FRONTEND_TAG=${IMAGE_TAG}" >> .env

# Runs Alembic `migrate` and recreates only updated containers without rebuilding on host
docker compose up -d --no-build --remove-orphans --wait --wait-timeout 180
docker logout ghcr.io >/dev/null 2>&1 || true

API_PORT=$(grep -E '^API_PORT=' .env | tail -n1 | cut -d= -f2 || true)
FRONTEND_PORT=$(grep -E '^FRONTEND_PORT=' .env | tail -n1 | cut -d= -f2 || true)
API_PORT="${API_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-6001}"

curl -fsS "http://127.0.0.1:${API_PORT}/health" >/dev/null
curl -fsS "http://127.0.0.1:${FRONTEND_PORT}/healthz" >/dev/null
docker compose ps
EOF
                            '''
                        } catch (Exception err) {
                            echo "Auto-deploy failed (${err.message}); rolling back tags if prior tags exist..."
                            if (prevBackendTag && prevFrontendTag) {
                                withEnv(["PREV_BACKEND_TAG=${prevBackendTag}", "PREV_FRONTEND_TAG=${prevFrontendTag}"]) {
                                    sh '''
                                        ssh -o StrictHostKeyChecking=no -o BatchMode=yes "${DEPLOY_USER}@${DEPLOY_HOST}" bash -s -- "${PREV_BACKEND_TAG}" "${PREV_FRONTEND_TAG}" "${DEPLOY_DIR}" <<'EOF' || true
set -euo pipefail
PREV_B="$1"
PREV_F="$2"
DEPLOY_DIR="$3"
cd "${DEPLOY_DIR}"
sed -i -E "s/^BACKEND_TAG=.*/BACKEND_TAG=${PREV_B}/" .env
sed -i -E "s/^FRONTEND_TAG=.*/FRONTEND_TAG=${PREV_F}/" .env
docker compose up -d --no-build --remove-orphans --wait --wait-timeout 180
EOF
                                    '''
                                }
                            }
                            throw err
                        }
                    }
                }
            }
        }
    }

    post {
        success {
            echo "NetGuard ${env.IMAGE_TAG} (${env.GIT_SHORT}) auto-deployed cleanly to ${env.DEPLOY_HOST}."
        }
        failure {
            echo "NetGuard pipeline failed at build ${env.IMAGE_TAG}."
        }
        always {
            sh '''
                docker logout ghcr.io >/dev/null 2>&1 || true
                docker rmi "${FRONTEND_IMAGE}:builder-${IMAGE_TAG}" >/dev/null 2>&1 || true
                docker rmi "${BACKEND_IMAGE}:${IMAGE_TAG}" "${FRONTEND_IMAGE}:${IMAGE_TAG}" >/dev/null 2>&1 || true
            '''
            cleanWs()
        }
    }
}