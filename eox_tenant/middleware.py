#!/usr/bin/python
"""
This file implements the Middleware support for the Open edX platform.
A microsite enables the following features:

1) Mapping of sub-domain name to a 'brand', e.g. foo-university.edx.org
2) Present a landing page with a listing of courses that are specific to the 'brand'
3) Ability to swap out some branding elements in the website
"""
import logging
import re

from django.conf import settings
from django.contrib.sites.shortcuts import get_current_site
from django.http import Http404, HttpResponseNotFound
from django.utils.deprecation import MiddlewareMixin
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey

from eox_tenant.edxapp_wrapper.edxmako_module import get_edxmako_module
from eox_tenant.edxapp_wrapper.site_configuration_module import get_configuration_helpers
from eox_tenant.edxapp_wrapper.theming_helpers import get_theming_helpers
from eox_tenant.tenant_wise.proxies import TenantSiteConfigProxy

configuration_helpers = get_configuration_helpers()
theming_helper = get_theming_helpers()
HOST_VALIDATION_RE = re.compile(r"^(?:[0-9]{1,3}\.){3}[0-9]{1,3}(:[0-9]{2,5})?$")
LOG = logging.getLogger(__name__)


class MicrositeCrossBrandingFilterMiddleware(MiddlewareMixin):
    """
    Middleware class that prevents a course defined in a branded ORG trough a microsite, to be displayed
    on a different microsite with a different branding.
    """

    def process_request(self, request):
        """
        Raise an 404 exception if the course being rendered belongs to an ORG in a
        microsite, but it is not the current microsite
        """
        path = request.path_info
        restricted_courses_pattern = "|".join(settings.EOX_TENANT_RESTRICTED_COURSE_PATTERNS)
        regex_path_match = re.compile(
            f'/({restricted_courses_pattern})/{settings.COURSE_ID_PATTERN}',
        )
        matched_regex = regex_path_match.match(path)

        # If there is no match, then we are not in a ORG-restricted area
        if matched_regex is None:
            return None

        course_id = matched_regex.group('course_id')
        try:
            course_key = CourseKey.from_string(course_id)
        except InvalidKeyError as error:
            raise Http404 from error

        # If the course org is the same as the current microsite
        org_filter = configuration_helpers.get_current_site_orgs()

        if isinstance(org_filter, list) and course_key.org in org_filter:
            return None

        # If the course does not belong to an ORG defined in a microsite
        all_orgs = configuration_helpers.get_all_orgs()
        if course_key.org not in all_orgs:
            return None

        # We could log some of the output here for forensic analysis
        raise Http404


class AvailableScreenMiddleware(MiddlewareMixin):
    """
    Middleware for Redirecting microsites to other domains or to error pages
    """

    def process_request(self, request):
        """
        This middleware handles redirections and error pages according to the
        business logic at edunext
        """
        domain = request.META.get('HTTP_HOST', "")

        if (
            not theming_helper.is_request_in_themed_site()
            and settings.FEATURES.get('USE_MICROSITE_AVAILABLE_SCREEN', False)
            and not bool(HOST_VALIDATION_RE.search(domain))
        ):
            return HttpResponseNotFound(
                get_edxmako_module().shortcuts.render_to_string(
                    'eox-tenant/not_found.html',
                    {'domain': domain, }
                )
            )

        return None


class CurrentSiteMiddleware(MiddlewareMixin):
    """
    Middleware class that defines the site and its configuration.

    This is a replacement of  <django.contrib.sites.middleware.CurrentSiteMiddleware>
    that uses as configuration the model TenantSiteConfigProxy.

    Original middleware info in https://docs.djangoproject.com/en/1.11/_modules/django/contrib/sites/middleware/
    """

    def process_request(self, request):
        """
        Get the current site for a given request a set the configuration.
        """
        site = get_current_site(request)
        site.configuration = TenantSiteConfigProxy()
        request.site = site


from urllib.parse import urlparse, parse_qs
import urllib.parse
from eox_tenant.models import Microsite, TenantConfig
from django.db import connections
from django.contrib.sites.models import Site # Import Site model


class CurrentSiteDatabase(MiddlewareMixin):
    """
    Middleware for sepcifing the database details - RV
    """
    #_original_site_id_for_request = 2 # Global/class variable to store original SITE_ID for current request

    def process_request(self, request):
        """
        Get the current site for a given request a set the configuration.
        """
        request._original_site_id_for_request = getattr(settings, 'SITE_ID', None)

        host = request.get_host().split(':')[0]  # get domain without port
        logging.info(f'host isssssssssssssssss {host}')


        normalized_host = host
        is_studio_request = False
        if host.startswith("studio."):
            normalized_host = host.replace("studio.", "", 1)
            is_studio_request = True

        default_db = "openedx"
        #target_site_id = settings.SITE_ID # Default to main site ID
        target_site_id = None
        logging.info(f'get currentSiteeee {get_current_site(request)} ')
        current_site = get_current_site(request)

        # --- STEP 1: Determine target_site_id from the domain ---
        try:
            site_obj = Site.objects.get(domain=normalized_host)
            target_site_id_from_domain = site_obj.id
            LOG.info(f"Middleware: Found Site ID {target_site_id_from_domain} for domain '{normalized_host}'.")
        except Site.DoesNotExist:
            LOG.warning(f"Middleware: No Django Site object found for domain '{normalized_host}'. Cannot determine specific SITE_ID.")
        except Exception as e:
            LOG.error(f"Middleware: Error looking up Site for domain '{normalized_host}': {e}", exc_info=True)

        try:
            # 2. Find TenantConfig for this site
            tenant_config = TenantConfig.objects.get_configurations(domain=normalized_host)
            database_name = None

            if tenant_config:
                lms_config = tenant_config.get("lms_configs", {})
                database_name = lms_config.get("DATABASE_NAME")
                logging.info(f'database_name for {normalized_host} is {database_name}')

            if not database_name:
                database_name = default_db

            if tenant_config:
                config_for_host = tenant_config.get("lms_configs", {})
                target_site = config_for_host.get("LMS_BASE_URL")
            
                if is_studio_request:
                    target_site = config_for_host['MFE_CONFIG']["STUDIO_BASE_URL"]
                logging.info(f'target siteeeeeeeeee {target_site}')
            target_site_id = Site.objects.get(domain=current_site).id
            logging.info(f'Get Target Site having {target_site_id}')

        except TenantConfig.DoesNotExist:
            # If no tenant config is found, default to default DB
            database_name = default_db

        current_db_name = connections['default'].settings_dict['NAME']
        logging.info(f"previous current database sett is {connections['default'].settings_dict['NAME']}")

        # Switch DB only if different
        if current_db_name != database_name:
            connections['default'].settings_dict['NAME'] = database_name
            connections['default'].close()


        try:
            from common.djangoapps.third_party_auth.models import OAuth2ProviderConfig
            OAuth2ProviderConfig.clear_cache()
            logging.info("Cleared third_party_auth OAuth2ProviderConfig cache after DB switch.")
        except Exception as e:
            logging.warning(f"Failed to clear OAuth2ProviderConfig cache: {e}")
            logging.info(f"current database sett is {connections['default'].settings_dict['NAME']}")



        if target_site_id is not None and settings.SITE_ID != target_site_id:
            settings.SITE_ID = target_site_id
            # Also clear Site cache to ensure correct Site object is fetched next time
            Site.objects.clear_cache()
            LOG.info(f"Middleware: Set Django settings.SITE_ID to {target_site_id} {settings.SITE_ID}.")
        elif not target_site_id and settings.SITE_ID != settings.DEFAULT_SITE_ID:
            # If no target_site_id (e.g., tenant not found) but settings.SITE_ID was changed, revert to default
            settings.SITE_ID = settings.DEFAULT_SITE_ID
            Site.objects.clear_cache()
            LOG.info(f"Middleware: Reverted Django settings.SITE_ID to default ({settings.DEFAULT_SITE_ID}).")
        else:
            LOG.debug(f"Middleware: Django settings.SITE_ID already {settings.SITE_ID}. No change needed.")





    def process_response(self, request, response):
        """
        Revert site ID and clear cache after the response.
        """
        # Revert settings.SITE_ID to its original value for this request
        if hasattr(request, '_original_site_id_for_request') and settings.SITE_ID != request._original_site_id_for_request:
            settings.SITE_ID = request._original_site_id_for_request
            Site.objects.clear_cache()
            LOG.debug(f"Middleware: Reverted settings.SITE_ID to original {request._original_site_id_for_request}.")
        
        # Ensure database connection is closed after the request (optional but good practice)
        connections['default'].close()
        LOG.debug(f"Middleware: Closed default DB connections for request to {request.get_host()}.")
        
        return response

