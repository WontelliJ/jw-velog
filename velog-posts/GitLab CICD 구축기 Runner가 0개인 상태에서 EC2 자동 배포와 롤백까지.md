<h1 id="gitlab-cicd-구축기-runner가-0개인-상태에서-ec2-자동-배포와-롤백까지">GitLab CI/CD 구축기: Runner가 0개인 상태에서 EC2 자동 배포와 롤백까지</h1>
<p>회사 홈페이지 리뉴얼 프로젝트를 진행하면서 React와 Vite로 작성한 프론트엔드를 AWS EC2에 배포하는 작업을 맡았다.</p>
<p>처음에는 빌드된 정적 파일을 Nginx에 올리고, GitLab CI/CD로 이 과정을 자동화하면 끝날 것이라고 생각했다. 하지만 실제로 진행해 보니 빌드 자체보다 <strong>빌드를 실행할 환경, 서버에 접속하는 과정, 배포 권한, 잘못된 배포를 복구하는 과정</strong>에서 더 많은 문제가 발생했다.</p>
<p>이번 글에서는 GitLab Runner가 하나도 없던 상태에서 시작해, 여러 오류를 해결하고 실제 자동 배포와 롤백까지 확인한 과정을 정리하려고 한다.</p>
<h2 id="1-프로젝트-환경과-배포-방식">1. 프로젝트 환경과 배포 방식</h2>
<p>먼저 프로젝트 환경은 다음과 같았다.</p>
<table>
<thead>
<tr>
<th>구분</th>
<th>기술 및 환경</th>
</tr>
</thead>
<tbody><tr>
<td>Frontend</td>
<td>React, Vite</td>
</tr>
<tr>
<td>Repository</td>
<td>Self-managed GitLab</td>
</tr>
<tr>
<td>CI Runner</td>
<td>Windows + WSL2 + Docker</td>
</tr>
<tr>
<td>Server</td>
<td>AWS EC2, Amazon Linux 2023</td>
</tr>
<tr>
<td>Web Server</td>
<td>Nginx</td>
</tr>
<tr>
<td>Deployment</td>
<td>SSH 기반 정적 파일 배포</td>
</tr>
<tr>
<td>Backend API</td>
<td>API Gateway, Lambda 연계</td>
</tr>
</tbody></table>
<p>프론트엔드는 Vite 빌드 결과인 <code>dist</code> 디렉터리를 Nginx가 제공하는 구조였다. 문의·채용 기능의 API는 별도 서버리스 구성으로 연결되므로 프론트엔드 배포를 위해 EC2에 백엔드 애플리케이션을 함께 실행할 필요는 없었다.</p>
<p>배포 환경 역시 t3.micro 인스턴스를 사용하고 있어, 서버에서 매번 Node.js 빌드를 수행하기보다는 CI에서 빌드를 완료하고 정적 파일만 전달하는 방식을 선택했다.</p>
<p>목표로 한 흐름은 다음과 같다.</p>
<pre><code class="language-text">Developer
    |
    v
GitLab Repository
    |
    | main 반영
    v
GitLab Pipeline
    |
    v
GitLab Runner
    |-- 테스트
    |-- Vite Build
    |-- dist 생성
    |
    v
SSH 배포
    |
    v
EC2
    |-- 기존 파일 백업
    |-- 새 파일 배치
    |-- HTTPS 검증
    |-- 실패 시 롤백
    |
    v
Nginx → 사용자</code></pre>
<p>중요한 점은 CI와 CD가 서로 다른 성공 조건을 가진다는 것이다.</p>
<p><strong>CI에서 빌드가 성공했다고 해서 실제 운영 서버에 해당 코드가 반영됐다는 뜻은 아니다.</strong></p>
<p>이 차이를 이번에 직접 경험했다.</p>
<h2 id="2-첫-번째-문제-pipeline은-있는데-runner가-없다">2. 첫 번째 문제: Pipeline은 있는데 Runner가 없다</h2>
<p>GitLab에 <code>.gitlab-ci.yml</code>을 추가하고 파이프라인을 실행하려 했지만, Job이 실행되지 않고 대기 상태에 머물렀다.</p>
<p>GitLab 설정을 확인했더니 Project, Group, Instance Runner가 모두 0개였다.</p>
<p>파이프라인을 정의한 파일은 존재하지만 이를 실행할 Runner가 없었던 것이다.</p>
<p>GitLab은 CI/CD 작업을 정의하고 관리하지만, 실제 명령어는 Runner가 실행한다. 따라서 YAML 파일만 작성한다고 자동으로 빌드가 수행되는 것은 아니다.</p>
<p>우선 사용 가능한 Windows PC에서 WSL2와 Docker Desktop을 이용해 GitLab Runner를 등록했다. Docker executor를 선택해 Job마다 컨테이너 환경에서 빌드하도록 구성했다.</p>
<p>그런데 Runner 등록 과정에서도 문제가 발생했다.</p>
<h3 id="tls-인증서-검증-오류">TLS 인증서 검증 오류</h3>
<p>Runner가 사내 GitLab 서버에 접속하면서 인증서 체인 검증 오류가 발생했다.</p>
<p>원인을 확인하는 과정에서 GitLab 서버가 제공하는 인증서 체인과 Runner 컨테이너의 신뢰 저장소를 점검했다. 초기 환경에서는 중간 인증서 체인이 충분히 구성되지 않아 Runner가 서버를 신뢰하지 못하는 문제가 있었다.</p>
<p>처음에는 인증서 검증 자체를 비활성화하는 방법도 떠올랐다. 하지만 그것은 TLS 연결의 안전성을 확인하는 과정을 생략하는 것이므로 근본적인 해결이 아니었다.</p>
<p>대신 정상적인 신뢰 인증서 체인을 Runner 환경에 등록하는 방식으로 문제를 해결했다.</p>
<p>여기서 알게 된 점은 <strong>브라우저에서 GitLab 사이트에 접속할 수 있다는 사실과 Runner 컨테이너가 해당 서버를 신뢰한다는 사실은 별개</strong>라는 것이다.</p>
<p>호스트 운영체제와 Docker 컨테이너가 서로 다른 인증서 신뢰 저장소를 사용할 수 있기 때문이다.</p>
<p>결과적으로 Runner가 Online 상태가 되었고, 실제 웹 빌드 Job도 통과했다.</p>
<p>다만 GitLab 서버가 올바른 전체 인증서 체인을 제공하도록 수정하는 것은 별도의 운영 개선 과제로 남았다.</p>
<h2 id="3-두-번째-문제-빌드는-성공했는데-ec2에-접속할-수-없다">3. 두 번째 문제: 빌드는 성공했는데 EC2에 접속할 수 없다</h2>
<p>Runner 등록 이후에는 테스트와 빌드가 실행됐다. 하지만 실제 배포를 시도하자 SSH 연결 단계에서 TCP Timeout이 발생했다.</p>
<p>처음에는 SSH 키나 계정 권한을 의심했다.</p>
<p>그러나 TCP Timeout은 아직 SSH 사용자 인증 단계에 도달하지 못했다는 의미다.</p>
<p>이 단계에서 인증키를 재발급해 봐야 원인을 해결할 수 없다.</p>
<p>그래서 점검 순서를 다시 정리했다.</p>
<table>
<thead>
<tr>
<th>확인 단계</th>
<th>실패 시 의심할 대상</th>
</tr>
</thead>
<tbody><tr>
<td>EC2 주소 확인</td>
<td>잘못된 IP, 오래된 대상</td>
</tr>
<tr>
<td>TCP 22번 포트 연결</td>
<td>Security Group, 라우팅, 방화벽</td>
</tr>
<tr>
<td>SSH 호스트키 검증</td>
<td>등록된 서버 호스트키 불일치</td>
</tr>
<tr>
<td>SSH 공개키 인증</td>
<td>사용자 계정, authorized_keys</td>
</tr>
<tr>
<td>원격 명령 실행</td>
<td>서버 파일 권한, 작업 경로</td>
</tr>
</tbody></table>
<p>실제로 조사해 보니 배포 설정에서 참조하던 EC2 IP가 현재 리뉴얼 인스턴스의 주소와 달랐다.</p>
<p>AWS를 담당하는 동료와 대상 인스턴스를 다시 확인하고, GitLab 배포 변수와 접속 대상 주소를 일치시켰다.</p>
<p>또한 EC2 Security Group의 SSH 접근을 Runner의 출구 IP로 제한했다.</p>
<p>연결 문제를 해결한 이후에는 TCP 통신과 서버 호스트키 검증이 정상적으로 통과했다.</p>
<p>이 경험을 통해 <strong>에러가 발생한 계층을 구분한 뒤 그 계층부터 확인해야 한다</strong>는 점을 배웠다.</p>
<p>네트워크 연결 자체가 되지 않는 상황에서 SSH 인증이나 Nginx 설정을 먼저 수정하는 것은 불필요한 작업이었다.</p>
<h2 id="4-세-번째-문제-서버에는-도달했지만-인증이-실패한다">4. 세 번째 문제: 서버에는 도달했지만 인증이 실패한다</h2>
<p>네트워크 문제가 해결되자 이번에는 다른 오류가 발생했다.</p>
<pre><code class="language-text">Permission denied (publickey)</code></pre>
<p>이전과 달리 이제는 EC2 서버에 도달하고 있었지만 SSH 사용자 인증이 통과하지 못했다.</p>
<p>GitLab에는 배포용 개인키를 Protected CI/CD 변수로 등록하고, EC2에는 해당 개인키와 짝을 이루는 공개키를 등록하는 구조였다.</p>
<p>여기서 처음 확인한 것은 개인키의 형식이 아니라 <strong>GitLab에 등록된 개인키와 EC2의 authorized_keys에 등록된 공개키가 실제로 한 쌍인지</strong>였다.</p>
<p>키의 SHA256 지문을 비교한 결과 서로 다른 키를 참조하고 있다는 것을 확인했다.</p>
<p>그동안 서버 접속용 키를 등록했다는 사실만 확인했지, CI에서 사용하는 키와 일치하는지는 검증하지 않았던 것이다.</p>
<p>AWS 담당자와 키 지문을 대조하고 올바른 공개키를 등록한 후 SSH 인증이 통과했다.</p>
<p>이번 과정에서 SSH 연결에 두 가지 검증이 있다는 것도 명확히 이해하게 됐다.</p>
<ul>
<li><strong>호스트키 검증:</strong> 내가 접속하려는 서버가 신뢰하는 서버인지 확인한다.</li>
<li><strong>사용자 공개키 인증:</strong> 접속을 시도하는 클라이언트가 해당 계정의 사용 권한을 갖고 있는지 확인한다.</li>
</ul>
<p>두 과정은 서로 다른 목적을 가진다.</p>
<p>호스트키 검증에 성공했다고 사용자 인증까지 성공하는 것은 아니며, 이를 하나의 SSH 오류로 묶어서 해결하려 하면 원인을 놓치기 쉽다.</p>
<h2 id="5-네-번째-문제-ssh-연결이-성공해도-배포는-끝나지-않는다">5. 네 번째 문제: SSH 연결이 성공해도 배포는 끝나지 않는다</h2>
<p>SSH 인증까지 해결했지만 배포 과정에는 아직 문제가 남아 있었다.</p>
<p>서버의 배포 작업 디렉터리가 생성되지 않았거나, 배포 계정에 기존 웹 루트의 일부 파일을 수정할 권한이 부족했다.</p>
<p>처음에는 권한을 넓게 부여하면 빠르게 해결할 수 있을 것 같았다.</p>
<p>하지만 웹 루트 전체에 <code>chmod -R 777</code> 같은 설정을 적용하는 것은 적절하지 않다고 판단했다.</p>
<p>배포 작업에 필요한 디렉터리와 파일을 구분하고, 전용 배포 계정에 필요한 권한만 부여하도록 조정했다. 서버 쪽 설정은 AWS 담당자와 협업해 진행했다.</p>
<p>이 과정에서 권한 점검 스크립트가 여러 경로를 미해결 상태로 보고하기도 했다.</p>
<p>다만 해당 결과가 나온 시점과 서버 권한 변경 시점이 겹쳐 있었기 때문에, 검사 결과만으로 문제가 계속된다고 단정할 수는 없었다.</p>
<p>최종적으로 실제 배포 Job을 다시 실행해 권한 오류가 해소된 것을 확인했다.</p>
<p><strong>점검 도구의 결과도 실행 시점과 환경을 함께 확인해야 한다</strong>는 점을 배운 부분이었다.</p>
<h2 id="6-배포-성공을-어떻게-검증할-것인가">6. 배포 성공을 어떻게 검증할 것인가?</h2>
<p>여기까지 해결하면 GitLab에서 EC2로 파일을 전달할 수 있게 된다.</p>
<p>그런데 한 가지 의문이 남았다.</p>
<blockquote>
<p>배포 Job이 성공하고 웹사이트에서 HTTP 200이 반환되면 정말 배포가 성공한 걸까?</p>
</blockquote>
<p>반드시 그렇지는 않다.</p>
<p>Nginx 기본 페이지가 반환될 수도 있고, 이전 버전의 프론트엔드 파일이 남아 있을 수도 있다. 특히 여러 가상 호스트가 설정된 환경에서는 IP 주소로 HTTP 요청을 보내는 것과 실제 운영 도메인으로 HTTPS 요청을 보내는 결과가 다를 수 있다.</p>
<p>그래서 단순히 HTTP 200만 확인하는 대신 다음 조건을 검증하도록 배포 절차를 보강했다.</p>
<h3 id="①-운영-도메인의-https-응답-검증">① 운영 도메인의 HTTPS 응답 검증</h3>
<p>IP 주소 기반의 HTTP 점검 대신 실제 서비스 도메인의 HTTPS 요청을 기준으로 검증했다.</p>
<p>이를 통해 운영 환경의 Host 헤더, TLS SNI, Nginx 가상 호스트 설정을 고려할 수 있게 됐다.</p>
<h3 id="②-배포된-커밋-sha-검증">② 배포된 커밋 SHA 검증</h3>
<p>GitLab <code>main</code>의 커밋 SHA와 운영 서버에 기록된 배포 버전이 일치하는지 확인했다.</p>
<p>예를 들어 빌드가 성공했더라도 이전 커밋이 운영 서버에 남아 있다면 배포 성공으로 판단하지 않는 것이다.</p>
<h3 id="③-실제-롤백과-파일-복원-검증">③ 실제 롤백과 파일 복원 검증</h3>
<p>배포 전에 기존 파일을 백업하고, 실패 시 복원할 수 있는 구조를 마련했다.</p>
<p>GitLab 환경 단위의 직렬화와 서버 측 <code>flock</code> 잠금을 이용해 중복 배포 충돌도 방지하도록 했다.</p>
<p>여기서 단순히 롤백 스크립트가 존재하는 것만으로 충분하지 않다고 생각했다.</p>
<p>실제로 이전 상태를 복구할 수 있는지 확인해야 했다.</p>
<p>최종적으로는 최초 배포, 실제 롤백, 재배포를 수행했고, <strong>기존 운영 파일 227개의 SHA256 해시를 비교해 복원 결과가 일치하는지 검증</strong>했다.</p>
<p>이 부분이 이번 작업에서 가장 의미 있는 결과였다.</p>
<p>정상 배포뿐 아니라 문제가 생겼을 때 이전 상태로 되돌리는 과정까지 검증했기 때문이다.</p>
<h2 id="7-왜-ssm이-아니라-ssh를-선택했을까">7. 왜 SSM이 아니라 SSH를 선택했을까?</h2>
<p>배포 방식을 결정하면서 SSH 외에 AWS Systems Manager(SSM)와 S3를 사용하는 방법도 검토했다.</p>
<p>SSH 방식은 GitLab Runner가 EC2에 연결해 빌드 산출물을 전달하는 구조다.</p>
<p>반면 SSM 방식은 산출물을 S3에 저장하고, Systems Manager를 통해 EC2에서 배포 명령을 실행하는 식으로 구성할 수 있다.</p>
<p>SSM 방식은 EC2의 SSH 포트를 직접 노출하지 않고도 배포할 수 있다는 장점이 있다.</p>
<p>실제로 AWS 쪽 SSM 명령 실행과 S3 접근 테스트까지는 진행했다.</p>
<p>하지만 Self-managed GitLab에서 AWS 역할을 안전하게 사용하려면 OIDC 신뢰 관계와 권한 구성을 추가로 마무리해야 했다. 당시에는 이 부분이 완료되지 않은 상태였다.</p>
<p>반면 SSH는 전용 배포 계정, 제한된 Security Group, Protected 변수와 검증된 호스트키를 활용해 배포를 완성할 수 있었다.</p>
<table>
<thead>
<tr>
<th>기준</th>
<th>SSH</th>
<th>S3 + SSM</th>
</tr>
</thead>
<tbody><tr>
<td>EC2 SSH 포트</td>
<td>접근 필요</td>
<td>배포용 개방 불필요</td>
</tr>
<tr>
<td>인증 방식</td>
<td>SSH 키</td>
<td>IAM/OIDC 등</td>
</tr>
<tr>
<td>초기 구성</td>
<td>비교적 단순</td>
<td>신원 연동·권한 구성 필요</td>
</tr>
<tr>
<td>운영 고려사항</td>
<td>키·접속 IP 관리</td>
<td>IAM·SSM·S3 권한 관리</td>
</tr>
<tr>
<td>프로젝트 적용</td>
<td>실제 배포 검증</td>
<td>AWS 측 기본 테스트까지 진행</td>
</tr>
</tbody></table>
<p>결국 이번에는 <strong>현재 환경에서 실제 검증 가능한 경로를 우선한다</strong>는 기준으로 SSH를 선택했다.</p>
<p>단, SSH가 SSM보다 일반적으로 더 좋거나 안전하다는 의미는 아니다.</p>
<p>장기적으로는 Runner의 네트워크 변화, SSH 키 관리, 운영 접근 제한 등을 고려해 SSM 기반 배포로 전환할 가치가 있다고 생각한다.</p>
<p>또한 이미 운영 중인 배포 경로가 있는 상황에서 실험 중인 다른 배포 구현을 무작정 병합하는 것도 피해야 했다.</p>
<p>같은 목적의 배포 방식이 두 개 동시에 활성화되면 오히려 운영 상태를 추적하기 어려워질 수 있기 때문이다.</p>
<h2 id="8-최종-결과와-남은-과제">8. 최종 결과와 남은 과제</h2>
<p>이번 작업의 시작 상태와 마지막 검증 결과를 비교하면 다음과 같다.</p>
<table>
<thead>
<tr>
<th>항목</th>
<th>처음</th>
<th>최종 확인</th>
</tr>
</thead>
<tbody><tr>
<td>GitLab Runner</td>
<td>0개</td>
<td>Docker Runner 등록 및 실행</td>
</tr>
<tr>
<td>CI 빌드</td>
<td>대기 상태</td>
<td>빌드 Job 통과</td>
</tr>
<tr>
<td>EC2 연결</td>
<td>TCP Timeout</td>
<td>SSH 연결 성공</td>
</tr>
<tr>
<td>SSH 인증</td>
<td>공개키 인증 실패</td>
<td>인증 성공</td>
</tr>
<tr>
<td>파일 배포</td>
<td>경로·권한 문제</td>
<td>실제 배포 성공</td>
</tr>
<tr>
<td>버전 확인</td>
<td>수동 확인에 의존</td>
<td>main/운영 SHA 일치</td>
</tr>
<tr>
<td>롤백</td>
<td>실배포 검증 전</td>
<td>롤백·재배포 검증</td>
</tr>
<tr>
<td>복원 검증</td>
<td>미확인</td>
<td>227개 파일 SHA256 일치</td>
</tr>
</tbody></table>
<p>최종 자동 배포 파이프라인이 통과했고, 배포된 커밋과 <code>main</code>의 커밋이 일치하는 것도 확인했다.</p>
<p>다만 이것이 서비스의 모든 기능에 대한 운영 검증을 의미하지는 않는다.</p>
<p>현재 Runner가 개인 PC 기반으로 실행된다는 점도 한계다. PC가 꺼져 있거나 네트워크 연결이 불안정하면 파이프라인이 정상적으로 처리되지 않을 수 있다.</p>
<p>또한 프론트엔드 배포가 성공했다고 해서 별도로 구성된 API와 외부 서비스 연동까지 정상이라고 단정할 수는 없다.</p>
<p>앞으로는 상시 실행 가능한 Runner 환경을 마련하고, 운영 기능별 통합 테스트와 배포 후 모니터링을 보강할 필요가 있다.</p>
<h2 id="9-마무리">9. 마무리</h2>
<p>이번 작업 전에는 CI/CD를 주로 빌드와 배포 명령을 자동으로 실행하는 과정이라고 이해했다.</p>
<p>하지만 실제로 구축해 보니 단순히 명령어를 실행하는 것보다 각 단계가 <strong>무엇을 보장하며, 무엇을 아직 보장하지 않는지</strong> 구분하는 일이 더 중요했다.</p>
<p>Runner가 Online이라는 것은 Job을 실행할 수 있다는 의미이지 빌드 성공을 의미하지 않는다.</p>
<p>빌드 성공은 정적 산출물이 생성됐다는 의미이지 EC2 배포 성공을 의미하지 않는다.</p>
<p>SSH 연결 성공은 서버에 접근할 수 있다는 의미이지 파일을 수정할 권한이 있다는 의미는 아니다.</p>
<p>마찬가지로 HTTP 200 응답은 서비스가 응답한다는 사실이지 내가 배포한 코드가 정확히 반영됐다는 증거는 아니다.</p>
<p>각 단계의 성공 조건을 구분하고 로그와 검증 결과로 확인하기 시작하면서 오류를 해결하는 순서도 명확해졌다.</p>
<p>특히 이번에 가장 크게 배운 점은 <strong>배포의 완료 조건에는 정상 동작뿐 아니라 실패했을 때 복구할 수 있다는 사실도 포함되어야 한다</strong>는 것이다.</p>
<p>앞으로 다른 서비스를 배포할 때도 단순히 파이프라인을 통과시키는 것에서 끝내지 않고, 실제 운영 버전과 복구 가능성까지 확인하는 습관을 가져가려고 한다.</p>
<hr />
<h3 id="참고-자료">참고 자료</h3>
<ul>
<li><a href="https://docs.gitlab.com/ci/runners/">GitLab Docs — GitLab Runner</a></li>
<li><a href="https://docs.gitlab.com/runner/configuration/tls-self-signed/">GitLab Docs — Self-signed certificates and custom CA</a></li>
<li><a href="https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/creating-security-group.html">AWS Docs — EC2 Security Group</a></li>
<li><a href="https://docs.aws.amazon.com/systems-manager/latest/userguide/run-command.html">AWS Docs — Systems Manager Run Command</a></li>
<li><a href="https://nginx.org/en/docs/http/ngx_http_core_module.html">Nginx Documentation — try_files 및 HTTP Core Module</a></li>
</ul>
<p><strong>태그:</strong> <code>GitLab</code> <code>CI/CD</code> <code>AWS</code> <code>EC2</code> <code>DevOps</code> <code>Troubleshooting</code></p>