import {
  CfnOutput,
  Duration,
  RemovalPolicy,
  Stack,
  aws_apigatewayv2_authorizers as authorizers,
  aws_cognito as cognito,
  aws_lambda as lambda,
  aws_logs as logs,
} from "aws-cdk-lib";
import { Construct } from "constructs";

export interface TruStoryCognitoAuthProps {
  prefix: string;
  /** Allowed OAuth callback URLs (authorization code + PKCE). */
  callbackUrls: string[];
  /** Allowed logout redirect URLs. */
  logoutUrls: string[];
}

/**
 * Cognito user pool for TruStory live auth mode.
 * No self sign-up. Admin-created users. Groups match Settings capability roles.
 * Optional TOTP MFA. Hosted UI with authorization code grant (public client, PKCE).
 *
 * Access tokens carry `client_id` (not always `aud`). A resource server custom scope
 * plus a Pre Token Generation V2 trigger sets `aud` to the resource server id so the
 * API Gateway HTTP API JWT authorizer can validate ACCESS tokens.
 */
export class TruStoryCognitoAuth extends Construct {
  readonly userPool: cognito.UserPool;
  readonly userPoolClient: cognito.UserPoolClient;
  readonly domain: cognito.UserPoolDomain;
  readonly resourceServer: cognito.UserPoolResourceServer;
  readonly jwtAuthorizer: authorizers.HttpJwtAuthorizer;
  readonly issuerUrl: string;
  /** Resource server identifier used as JWT `aud` on access tokens. */
  readonly apiAudience: string;

  constructor(scope: Construct, id: string, props: TruStoryCognitoAuthProps) {
    super(scope, id);
    const stack = Stack.of(this);
    const p = props.prefix;
    this.apiAudience = `${p}-api`;

    this.userPool = new cognito.UserPool(this, "UserPool", {
      userPoolName: `${p}-users`,
      selfSignUpEnabled: false,
      signInAliases: { email: true },
      autoVerify: { email: true },
      standardAttributes: {
        email: { required: true, mutable: false },
      },
      passwordPolicy: {
        minLength: 12,
        requireLowercase: true,
        requireUppercase: true,
        requireDigits: true,
        requireSymbols: true,
        tempPasswordValidity: Duration.days(7),
      },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      mfa: cognito.Mfa.OPTIONAL,
      mfaSecondFactor: { sms: false, otp: true },
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // Inject aud on access tokens for API Gateway HTTP API JWT authorizer.
    const preToken = new lambda.Function(this, "PreTokenFn", {
      functionName: `${p}-cognito-pre-token`,
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "index.handler",
      timeout: Duration.seconds(5),
      memorySize: 128,
      environment: { API_AUDIENCE: this.apiAudience },
      logGroup: new logs.LogGroup(this, "PreTokenLogs", {
        logGroupName: `/aws/lambda/${p}-cognito-pre-token`,
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: RemovalPolicy.DESTROY,
      }),
      code: lambda.Code.fromInline(`
import os

def handler(event, _context):
    api_audience = os.environ.get("API_AUDIENCE", "").strip()
    if not api_audience:
        return event
    if event.get("response") is None:
        event["response"] = {}
    version = str(event.get("version") or "1")
    if version.startswith("2"):
        details = event["response"].get("claimsAndScopeOverrideDetails")
        if details is None:
            details = {}
            event["response"]["claimsAndScopeOverrideDetails"] = details
        access = details.get("accessTokenGeneration")
        if access is None:
            access = {}
            details["accessTokenGeneration"] = access
        claims = access.get("claimsToAddOrOverride")
        if claims is None:
            claims = {}
            access["claimsToAddOrOverride"] = claims
        claims["aud"] = api_audience
    else:
        details = event["response"].get("claimsOverrideDetails")
        if details is None:
            details = {}
            event["response"]["claimsOverrideDetails"] = details
        claims = details.get("claimsToAddOrOverride")
        if claims is None:
            claims = {}
            details["claimsToAddOrOverride"] = claims
        claims["aud"] = api_audience
    return event
`),
    });
    this.userPool.addTrigger(
      cognito.UserPoolOperation.PRE_TOKEN_GENERATION_CONFIG,
      preToken,
      cognito.LambdaVersion.V2_0
    );

    for (const group of ["investigator", "reviewer", "admin"] as const) {
      new cognito.CfnUserPoolGroup(this, `Group${group}`, {
        userPoolId: this.userPool.userPoolId,
        groupName: group,
        description: `TruStory ${group} role (Settings capability matrix)`,
      });
    }

    const accessScope: cognito.ResourceServerScope = {
      scopeName: "access",
      scopeDescription: "Call the TruStory HTTP API with an access token",
    };
    this.resourceServer = this.userPool.addResourceServer("ApiResource", {
      identifier: this.apiAudience,
      userPoolResourceServerName: `${p} API`,
      scopes: [accessScope],
    });
    const apiAccessScope = cognito.OAuthScope.resourceServer(
      this.resourceServer,
      accessScope
    );

    this.userPoolClient = this.userPool.addClient("WebClient", {
      userPoolClientName: `${p}-web`,
      generateSecret: false,
      authFlows: {
        userSrp: true,
        // Allows scripted token checks (admin-initiate-auth) without Hosted UI.
        adminUserPassword: true,
      },
      oAuth: {
        flows: { authorizationCodeGrant: true },
        scopes: [
          cognito.OAuthScope.OPENID,
          cognito.OAuthScope.EMAIL,
          cognito.OAuthScope.PROFILE,
          apiAccessScope,
        ],
        callbackUrls: props.callbackUrls,
        logoutUrls: props.logoutUrls,
      },
      preventUserExistenceErrors: true,
      enableTokenRevocation: true,
      accessTokenValidity: Duration.minutes(30),
      idTokenValidity: Duration.minutes(30),
      refreshTokenValidity: Duration.days(1),
    });
    this.userPoolClient.node.addDependency(this.resourceServer);

    // Cognito hosted UI domain prefix must be globally unique within the region.
    this.domain = this.userPool.addDomain("Domain", {
      cognitoDomain: { domainPrefix: `${p}-auth` },
    });

    this.issuerUrl = `https://cognito-idp.${stack.region}.amazonaws.com/${this.userPool.userPoolId}`;
    // Audience must be the resource server id so ACCESS tokens (with aud) validate.
    this.jwtAuthorizer = new authorizers.HttpJwtAuthorizer(
      "CognitoJwtAuthorizer",
      this.issuerUrl,
      {
        jwtAudience: [this.apiAudience],
        identitySource: ["$request.header.Authorization"],
      }
    );

    new CfnOutput(this, "OutCognitoUserPoolId", {
      value: this.userPool.userPoolId,
      description: "Cognito user pool id",
    });
    new CfnOutput(this, "OutCognitoClientId", {
      value: this.userPoolClient.userPoolClientId,
      description: "Cognito app client id (public, PKCE)",
    });
    new CfnOutput(this, "OutCognitoDomain", {
      value: this.domain.baseUrl(),
      description: "Cognito hosted UI base URL",
    });
    new CfnOutput(this, "OutCognitoIssuer", {
      value: this.issuerUrl,
      description: "JWT issuer for API Gateway HTTP API authorizer",
    });
    new CfnOutput(this, "OutCognitoAudience", {
      value: this.apiAudience,
      description: "JWT aud claim on access tokens (resource server id)",
    });
  }
}
