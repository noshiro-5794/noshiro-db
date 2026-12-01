import { useState } from 'react';
import { getRouteApi, Link, useLocation } from '@tanstack/react-router';
import { useQuery } from '@tanstack/react-query';
import { Network } from 'lucide-react';
import { useAuth } from '@/entities/session';
import { useI18n } from '@/shared/i18n';
import { libraryQueries } from '@/entities/library';
import { subjectQueries } from '@/entities/subject';
import {
  CharactersSection,
  EpisodesSection,
  MarkEditorDialog,
  metaOf,
  seoDescriptionOf,
  seoImageOf,
  RelationsSection,
  PublicReviewsSection,
  SubjectDescriptionSection,
  SubjectMarkSection,
  SubjectMetadataSection,
  subjectAttributes,
  SubjectReviewSection,
  SubjectSectionNav,
  SubjectSidebar,
  titleOf,
} from '@/features/subject-detail';
import { parseUuid } from '@/shared/lib/validation';
import { routes } from '@/shared/routing/paths';
import { currentRoutePath, routeBackState } from '@/shared/routing/route-state';
import { Seo } from '@/shared/seo/Seo';
import { Button } from '@/shared/ui/Button';
import { EmptyState, ErrorState, LoadingState } from '@/shared/ui/FeedbackState';
import { Page } from '@/shared/ui/Page';
import { PageHeading } from '@/shared/ui/PageHeading';

const subjectRoute = getRouteApi('/entities/$subjectId');

export function SubjectPage() {
  const { locale, t } = useI18n();
  const params = subjectRoute.useParams();
  const subjectId = parseUuid(params.subjectId);
  const location = useLocation();
  const auth = useAuth();
  const isAuthenticated = auth.isAuthenticated;
  const [isMarkDialogOpen, setIsMarkDialogOpen] = useState(false);

  const detailQuery = useQuery({
    ...subjectQueries.detail(subjectId ?? '', locale),
    enabled: Boolean(subjectId),
  });
  const contextQuery = useQuery({
    ...libraryQueries.subjectContext(subjectId ?? ''),
    enabled: Boolean(subjectId) && isAuthenticated,
  });
  const progressQuery = useQuery({
    ...libraryQueries.progress(subjectId ?? ''),
    enabled: Boolean(subjectId) && isAuthenticated,
  });

  const userSubject = contextQuery.data?.user_subject ?? null;
  const progress = progressQuery.data ?? contextQuery.data?.progress;

  if (!subjectId) {
    return (
      <Page title={t('subject.title')} eyebrow={t('subject.title')}>
        <EmptyState title={t('subject.missingTitle')} description={t('subject.missingBody')} />
      </Page>
    );
  }

  if (detailQuery.isLoading) {
    return (
      <Page title={t('subject.title')} eyebrow={t('subject.title')}>
        <LoadingState title={t('subject.loadingTitle')} />
      </Page>
    );
  }

  if (detailQuery.isError || !detailQuery.data) {
    return (
      <Page title={t('subject.title')} eyebrow={t('subject.title')}>
        <ErrorState title={t('subject.errorTitle')} description={t('subject.errorBody')} />
      </Page>
    );
  }

  const subject = detailQuery.data;
  const metadata = subjectAttributes(subject);
  const finishedPrimaryCount = progress?.finished_count ?? 0;
  const totalPrimaryCount = progress?.total_episodes ?? subject.episode_count;
  const anchorScrollClass = 'scroll-mt-[calc(var(--ui-sticky-content-top)+3rem)]';
  const overviewSectionClass = `${anchorScrollClass} border-t-0 pt-0`;
  const detailLinkState = routeBackState(location, titleOf(subject, t('common.untitledSubject')));
  const loginState = { returnTo: currentRoutePath(location) };

  return (
    <Page hideHeader ownHeading seo={false} title={titleOf(subject, t('common.untitledSubject'))}>
      <Seo
        title={titleOf(subject, t('common.untitledSubject'))}
        description={seoDescriptionOf(subject)}
        image={seoImageOf(subject)}
        path={routes.entity(subject.id)}
      />
      <SubjectSectionNav showMetadata={metadata.length > 0} />
      <PageHeading
        actions={
          <Button
            asChild
            aria-label={t('subject.graph')}
            className="border-[var(--ui-accent-border)] text-[var(--ui-accent-text)] hover:bg-[var(--ui-accent-soft)]"
            size="icon"
            tooltip={t('subject.graph')}
            type="button"
            variant="secondary"
          >
            <Link params={{ subjectId: subject.id }} title={t('subject.graph')} to="/entities/$subjectId/graph">
              <Network className="size-4" />
            </Link>
          </Button>
        }
        description={metaOf(subject, t)}
        eyebrow={t('subject.title')}
        title={titleOf(subject, t('common.untitledSubject'))}
      />
      {subject.original_title ? (
        <p className="mb-5 mt-1 text-sm text-muted-foreground">
          <span className="mr-2">{t('subject.originalTitle')}</span>
          <span lang={subject.original_title.language}>{subject.original_title.text}</span>
        </p>
      ) : null}
      <div className="grid items-start gap-6 lg:grid-cols-[260px_minmax(0,1fr)]">
        {/* Artwork leads on a phone; the sections follow the cover. */}
        <div className="order-1 min-w-0 lg:order-1">
          <SubjectSidebar key={`${subject.id}:${locale}`} subject={subject} />
        </div>

        <div className="order-2 grid gap-5 self-start lg:order-2">
          <div className="grid gap-x-6 gap-y-5 lg:grid-cols-2">
            <SubjectMarkSection
              collectionAvailable={subject.collection_available === true}
              className={overviewSectionClass}
              context={contextQuery.data}
              finishedCount={finishedPrimaryCount}
              isAuthenticated={isAuthenticated}
              isError={contextQuery.isError}
              isLoading={contextQuery.isLoading}
              loginState={loginState}
              totalCount={totalPrimaryCount}
              onEdit={() => {
                setIsMarkDialogOpen(true);
              }}
              onRetry={() => void contextQuery.refetch()}
            />
            <SubjectReviewSection
              canCreateReview={Boolean(userSubject)}
              className={overviewSectionClass}
              detailLinkState={detailLinkState}
              isError={isAuthenticated && contextQuery.isError}
              isLoading={isAuthenticated && contextQuery.isLoading}
              reviews={contextQuery.data?.reviews ?? []}
              subjectId={subjectId}
              onRetry={() => void contextQuery.refetch()}
            />
          </div>

          <SubjectDescriptionSection className={anchorScrollClass} subject={subject} />

          {metadata.length > 0 ? <SubjectMetadataSection attributes={metadata} className={anchorScrollClass} /> : null}

          <EpisodesSection
            key={subject.id}
            className={anchorScrollClass}
            progress={progress}
            subject={subject}
            userSubjectExists={Boolean(userSubject)}
          />

          <CharactersSection key={`characters:${subject.id}`} className={anchorScrollClass} subjectId={subject.id} />

          <RelationsSection
            key={`relations:${subject.id}`}
            className={anchorScrollClass}
            subjectId={subject.id}
            subjectTitle={titleOf(subject, t('common.untitledSubject'))}
          />

          <PublicReviewsSection
            key={`public-reviews:${subject.id}`}
            className={anchorScrollClass}
            subjectId={subject.id}
            subjectTitle={titleOf(subject, t('common.untitledSubject'))}
          />
        </div>
      </div>
      <MarkEditorDialog
        context={contextQuery.data}
        open={isMarkDialogOpen && (subject.collection_available || Boolean(userSubject))}
        subjectId={subjectId}
        totalEpisodeCount={totalPrimaryCount}
        onOpenChange={setIsMarkDialogOpen}
      />
    </Page>
  );
}
