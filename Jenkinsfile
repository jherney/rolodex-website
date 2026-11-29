// Jenkins runs on localhost, so GitHub can't push webhooks to it: poll main every ~5 minutes instead.
properties([pipelineTriggers([pollSCM('H/5 * * * *')])])

node {
  stage('SCM') { checkout scm }
  stage('SonarQube Analysis') {
    def scannerHome = tool 'SonarScanner';
    withSonarQubeEnv() { sh "${scannerHome}/bin/sonar-scanner" }
  }
}
